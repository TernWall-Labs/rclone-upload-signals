#!/usr/bin/env python3
"""Runs ONE planned trial on the sandbox and writes its raw evidence.

Usage:
  sudo python3 run_trial.py --design <design.jsonl> --trial <trial_id> --results <results/<run>>
     [--data-root /var/tmp/twr] [--rclone /usr/local/bin/rclone]

Steps 1 to 12 of INTERFACE.md (draft 0.2), "One trial, in order".
It never scores a trial. The only live decisions: when the trial ends,
and in Part B when the one signal under test has fired.

Exit code 0 when the trial reached an end state and its evidence is
written, whatever the end state. Non-zero (with the reason on stderr) when
it could not even write evidence: bad arguments, not root, unknown trial,
or the trial folder already exists.
"""
import argparse
import gzip
import hashlib
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import twrlib  # noqa: E402
import checker as checkmod  # noqa: E402
import cleanup as cleanmod  # noqa: E402
from backend import Backend, link_names, SERVE_RC_PORT  # noqa: E402

DEFAULTS = {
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
LATE_READ_WAIT_S = 60          # plan: polling starts after the remote has been complete for 60 s
NO_WRITES_WATCH_S = 30         # ruling 18: the no_writes control watches for 30 s after time zero
CUT_FORCE_AFTER_S = 60         # INTERFACE: kill if still alive 60 s after term/unmount
WRITER_GRACE_S = 60            # after writer_timeout_s, how long the writer may still finish
PREPARE_TIMEOUT_S = 600
WATCH_ACK_TIMEOUT_S = 10       # finding 22: the trial folder must be watched before the writer starts
OBS_CHECK_S = 0.25             # ruling 85: each observer is checked at least once a second
OBS_MAX_CHECK_GAP_NS = 1_000_000_000
OBS_STOP_S = 15                # an observer must exit 0 within this after it is asked to stop
OBS_FIRST_TIMEOUT_S = 10       # the first record of every observer before the writer starts
MOUNT_READY_S = 30             # a new mount must answer within this
RESTART_READY_S = 300          # ruling 131: at write-back 0 rclone uploads its saved files before the restart mount is ready
LAZY_UNMOUNT_LIMIT_S = 30      # fusermount3 -uz is ended after this (it runs without blocking)
OBSERVERS = ("heartbeat", "watcher", "checker", "poller")


class SetupFailure(Exception):
    pass


class Aborted(BaseException):
    pass


def zero_counter(dc, key):
    """Finding 20: a counter is 'zero' only when it is a real whole number 0 (not False,
    not 0.0, not null, not missing)."""
    v = dc.get(key) if isinstance(dc, dict) else None
    return type(v) is int and v == 0


def no_transfer(body):
    """Finding 20: core/stats lists no active transfer only when the field is absent or
    an empty list. null or anything else is no reading."""
    if not isinstance(body, dict):
        return False
    if "transferring" not in body:
        return True
    t = body["transferring"]
    return isinstance(t, list) and len(t) == 0


class ServerPolls(threading.Thread):
    """Polls the server's own core/stats from the cut onward into serverpolls.jsonl, in
    its own thread, so that a blocked cut action never stops it (finding 9).

    Ruling 85: each line is one cycle with one call: "cycle" starts at 0 and rises by 1,
    "pos" is 0. pause() lets the current call finish and holds the next one, so that the
    runner can judge the newest reply knowing that no newer one exists (ruling 76)."""

    def __init__(self, host, port, timeout_s, step_s, path):
        super().__init__(daemon=True)
        self.rc = twrlib.RcClient(host, port, timeout_s)
        self.timeout_s = timeout_s
        self.step_s = step_s
        self.out = twrlib.Jsonl(path)
        self.stop_ev = threading.Event()
        self.wake = threading.Event()
        self.pause_req = threading.Event()
        self.paused = threading.Event()
        self.lock = threading.Lock()
        self.new = []
        self.error = None

    def run(self):
        cycle = 0
        try:
            while not self.stop_ev.is_set():
                if self.pause_req.is_set():
                    self.paused.set()
                    while self.pause_req.is_set() and not self.stop_ev.is_set():
                        self.wake.wait(0.01)
                        self.wake.clear()
                    self.paused.clear()
                    continue
                res = self.rc.call("core/stats")
                res.pop("_raw_body", None)
                rec = {"cycle": cycle, "pos": 0, "call": "core/stats"}
                rec.update(res)
                self.out.write(rec)
                with self.lock:
                    self.new.append(rec)
                cycle += 1
                self.wake.wait(self.step_s)
                self.wake.clear()
        except Exception as e:  # noqa: BLE001 - reported by the trial
            self.error = "%s: %s" % (type(e).__name__, e)
        finally:
            self.paused.set()

    def take(self):
        with self.lock:
            out, self.new = self.new, []
        return out

    def pause(self):
        """True once no call is in flight and none will start until resume()."""
        self.pause_req.set()
        self.wake.set()
        return self.paused.wait(self.timeout_s + self.step_s + 2)

    def resume(self):
        self.pause_req.clear()
        self.wake.set()

    def finish(self):
        self.stop_ev.set()
        self.wake.set()
        self.join(timeout=5)
        self.rc.close()
        self.out.close()


class Observers(threading.Thread):
    """Ruling 75 and 85: the heartbeat, watcher, checker and poller (and in a restart the
    checker2 and poller2) must start, stay alive and stop cleanly.

    This thread checks every observer that is still needed every OBS_CHECK_S, and notes the
    runner's clock when it first has the observer's first record in hand. stop() records
    when the runner asked the observer to stop, its exit code, and whether it was clean:
    alive at every check (with no gap of more than 1 s between checks), alive when asked to
    stop, and exited 0 inside OBS_STOP_S."""

    def __init__(self):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.rec = {}        # name -> the trial.json record
        self.notes = {}      # name -> checks, gaps and why not clean (not evidence shapes)
        self.procs = {}
        self.first = {}      # name -> (Tail, predicate)
        self.expected = set()
        self.dead = {}
        self.last_check = {}
        self.stop_ev = threading.Event()

    def add(self, name, proc, path, pred):
        with self.lock:
            self.rec[name] = {"pid": proc.pid, "started_mono_ns": None, "started_real_ns": None,
                              "stopped_mono_ns": None, "stopped_real_ns": None, "exit": None, "clean": None}
            self.notes[name] = {"checks": 0, "max_check_gap_ms": None, "why_not_clean": []}
            self.procs[name] = proc
            self.first[name] = (twrlib.Tail(path), pred)
            self.expected.add(name)
            self.last_check[name] = twrlib.mono()

    def _first(self, name):
        r = self.rec[name]
        if r["started_mono_ns"] is not None or name not in self.first:
            return
        tail, pred = self.first[name]
        for line in tail.read():
            if isinstance(line, dict) and pred(line):
                r["started_mono_ns"], r["started_real_ns"] = twrlib.clocks()
                self.first.pop(name, None)
                return

    def check_once(self):
        with self.lock:
            now = twrlib.mono()
            for name in list(self.expected):
                n = self.notes[name]
                gap = now - self.last_check[name]
                n["max_check_gap_ms"] = max(n["max_check_gap_ms"] or 0, gap / 1e6)
                self.last_check[name] = now
                n["checks"] += 1
                if self.procs[name].poll() is not None and name not in self.dead:
                    self.dead[name] = "%s exited (code %s) while it was still needed" % (
                        name, self.procs[name].returncode)
                self._first(name)

    def run(self):
        while not self.stop_ev.wait(OBS_CHECK_S):
            try:
                self.check_once()
            except Exception as e:  # noqa: BLE001 - noted; the stop records show it
                with self.lock:
                    for name in self.expected:
                        self.notes[name]["why_not_clean"].append("check failed: %s" % e)

    def started(self, name):
        with self.lock:
            if name in self.rec:
                self._first(name)
                return self.rec[name]["started_mono_ns"] is not None
            return False

    def dead_now(self):
        with self.lock:
            return [self.dead[n] for n in sorted(self.dead) if n in self.expected]

    def stop(self, name, sig=signal.SIGTERM, wait_s=OBS_STOP_S):
        """Ask one observer to stop. Returns the stop clocks, or None if it is not known or
        was stopped already."""
        with self.lock:
            if name not in self.rec or self.rec[name]["stopped_mono_ns"] is not None:
                return None
            self._first(name)
            r, n = self.rec[name], self.notes[name]
            p = self.procs[name]
            now = twrlib.mono()
            if name in self.expected:
                gap = now - self.last_check[name]
                n["max_check_gap_ms"] = max(n["max_check_gap_ms"] or 0, gap / 1e6)
            alive = p.poll() is None
            self.expected.discard(name)
            r["stopped_mono_ns"], r["stopped_real_ns"] = twrlib.clocks()
        res = twrlib.stop_process(p, sig, wait_s=wait_s, kill_after=True)
        with self.lock:
            r["exit"] = p.returncode
            why = n["why_not_clean"]
            if name in self.dead:
                why.append(self.dead[name])
            if not alive:
                why.append("not alive when asked to stop")
            if res.get("killed"):
                why.append("did not exit within %d s of the stop signal; killed" % wait_s)
            if p.returncode != 0:
                why.append("exit code %s" % p.returncode)
            if (n["max_check_gap_ms"] or 0) > OBS_MAX_CHECK_GAP_NS / 1e6:
                why.append("not checked for %.0f ms" % n["max_check_gap_ms"])
            r["clean"] = not why
            return r["stopped_mono_ns"], r["stopped_real_ns"]

    def record(self, names):
        with self.lock:
            # Ruling 88: an observer that was never started keeps its entry, with nulls and clean false.
            never = {"pid": None, "started_mono_ns": None, "started_real_ns": None,
                     "stopped_mono_ns": None, "stopped_real_ns": None, "exit": None, "clean": False}
            return {k: (dict(self.rec[k]) if k in self.rec else dict(never)) for k in names}

    def finish(self):
        self.stop_ev.set()


def ns_to_s(ns):
    return None if ns is None else ns / 1e9


def win_safe(name):
    return "".join("%%%02X" % ord(c) if c in '<>:"\\|?*%' else c for c in name)


def load_design_line(path, trial):
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if rec.get("trial_id") == trial:
                return rec
    return None


def sha256_path(p):
    try:
        return twrlib.sha256_file(p)
    except OSError:
        return None


class Trial:
    def __init__(self, a, plan):
        self.a = a
        self.plan = plan
        self.tid = plan["trial_id"]
        self.results = os.path.realpath(a.results)
        self.ev = os.path.join(self.results, "trials", self.tid)
        self.data = os.path.join(os.path.realpath(a.data_root), self.tid)
        self.remote = os.path.join(self.data, "remote")
        self.cache = os.path.join(self.data, "cache")
        self.mnt = os.path.join(self.data, "mnt")
        self.logs = os.path.join(self.data, "logs")
        self.rundir = os.path.join(self.data, "run")
        self.rclone = a.rclone
        # Every setting in force: the defaults, then the design's overrides (ruling 24:
        # reduced-observation trials get their poll interval, gap and log level from design.py).
        st = dict(DEFAULTS)
        st.update(plan.get("settings") or {})
        self.s = st
        self.kind = plan.get("kind")
        self.control = plan.get("control")
        self.part_b = self.kind == "b"
        self.errors = []
        self.T = {}                     # trial.json
        self.procs = {}                 # name -> Popen
        self.backend = None
        self.t0 = None                  # (mono, real)
        self.writer_start = None
        self.restored = None
        self.restore_due = None
        self.end_state = None
        self.ended_by = None
        self.cut = None
        self.cycles = {}
        self.s4_run_start = None
        self.s4_last_recv = None
        self.fired = None
        self.complete_since = None
        self.last_scan_end = None
        self.last_scan_seq = -1
        self.last_event_read = None
        self.writer_buf = b""
        self.writer_done = False
        self.writer_failed = None
        self.mount_argv = None
        self.mount_pids = []
        self.poller_started = None
        self.netem_set = False
        self.checker_expected = False
        self.mount_port = None
        self.proxy_port = None
        self.ctxfile = os.path.join(self.rundir, "ctx.json")
        self.restore_failed = False
        self.writer_harness_failed = None
        self.scan_read_errors = 0
        self.late_polls = 0
        self.deadline_drain_until = None
        self.watcher_expected = False
        self.ack_seq = 0
        self.ack_req = os.path.join(self.rundir, "watcher.ackreq")
        self.ack_file = os.path.join(self.rundir, "watcher.ack")
        self.sp = None
        self.obs = Observers()
        # Ruling 103: the mount process (by name) and the server that the trial's plan needs alive
        # now. None/False during a planned outage, after a planned cut and in shutdown.
        self.need_mount = None
        self.need_server = False

    # ------------------------------------------------------------ helpers
    def p(self, name):
        return os.path.join(self.ev, name)

    def pidfile(self, name):
        return os.path.join(self.rundir, name + ".pid")

    def err(self, msg):
        self.errors.append(msg)
        sys.stderr.write("[%s] %s\n" % (self.tid, msg))

    def harness_fail(self, msg):
        """Ruling 43: a harness step failed to measure something. The trial ends as
        harness_error (a failed cut action is a result, not this)."""
        self.err(msg)
        if self.end_state != "interrupted":
            self.end_state = "harness_error"

    def save_state(self):
        n = link_names(self.tid)
        st = {"trial": self.tid, "evidence_dir": self.ev, "netns": n["netns"], "veth_host": n["veth_host"],
              "mnt": self.mnt, "serve_pids": self.backend.pids if self.backend else []}
        tmp = os.path.join(self.data, "state.json.tmp")
        with open(tmp, "w") as f:
            json.dump(st, f)
        os.replace(tmp, os.path.join(self.data, "state.json"))

    def write_trial_json(self):
        twrlib.write_json_atomic(self.p("trial.json"), self.T)

    def spawn(self, name, argv, **kw):
        logf = open(os.path.join(self.logs, name + ".stderr"), "ab")
        try:
            pr = twrlib.spawn(argv, stdout=kw.pop("stdout", logf), stderr=logf,
                              stdin=kw.pop("stdin", subprocess.DEVNULL), pidfile=self.pidfile(name))
        finally:
            logf.close()
        self.procs[name] = pr
        return pr

    def py(self, script):
        return [sys.executable, "-u", os.path.join(HERE, script)]

    def stop(self, name, sig=signal.SIGTERM, wait_s=15):
        pr = self.procs.get(name)
        if pr is None:
            return None
        return twrlib.stop_process(pr, sig, wait_s=wait_s)

    # ------------------------------------------------------------ main
    def run(self):
        os.makedirs(os.path.join(self.results, "trials"), exist_ok=True)
        os.makedirs(self.ev)
        for d in (self.remote, self.cache, self.mnt, self.logs, self.rundir):
            os.makedirs(d, exist_ok=True)
        self.save_state()
        # ruling 12: every .jsonl line of this trial carries trial_id, boot_id and mount_pid
        twrlib.write_ctx(self.ctxfile, self.tid, None)
        os.environ[twrlib.CTX_ENV] = self.ctxfile
        self.T = dict(self.plan)
        self.T.update({"state": "started"})
        self.T.update(twrlib.stamp("start"))
        self.T["boot_id_start"] = twrlib.boot_id()
        # ruling 13: every setting in force under the one key "settings"
        self.T["settings_from_design"] = self.plan.get("settings") or {}
        self.T["settings"] = dict(self.s)
        self.T["rerun_of"] = self.rerun_of()             # ruling 25
        self.T["poll_via_proxy"] = self.control == "lie"
        self.T["data_dir"] = self.data
        self.T["runner_pid"] = os.getpid()
        # what the stale clean-up did is in this trial's output log; only the count is kept
        # here, because the report names other trials' IDs
        self.T["stale_cleanup_dirs"] = len(getattr(self, "stale", None) or {})
        self.T["poller_stopped_mono_ns"] = self.T["poller_stopped_real_ns"] = None
        self.T["checker_stopped_mono_ns"] = self.T["checker_stopped_real_ns"] = None
        self.write_trial_json()                      # step 1
        self.blog = twrlib.Jsonl(self.p("backend.jsonl"))
        self.T.update({"bundle_sha256": self.bundle_hash(), "rclone_sha256": sha256_path(self.rclone),
                       "rclone_version": self.rclone_version()})
        self.write_trial_json()
        try:
            self.run_steps()
        finally:
            for sg in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sg, signal.SIG_IGN)
            self.finish()

    def run_steps(self):
        """The trial's steps, with every way they can stop turned into an end state."""
        try:
            self.steps()
        except SetupFailure as e:
            self.err("setup failure: %s" % e)
            self.end_state = self.end_state or "setup_failure"
            self.ended_by = self.ended_by or "error"
        except Aborted as e:
            # Finding 68: a stop or an unexpected error is a harness_error whatever state the
            # trial had reached (a writer_timeout set just before must not hide it); only an
            # interruption is kept.
            self.harness_fail("runner stopped by signal %s" % e)
            self.ended_by = self.ended_by or "error"
        except Exception as e:
            self.harness_fail("harness error: %s\n%s" % (e, traceback.format_exc()))
            self.ended_by = self.ended_by or "error"

    def bundle_hash(self):
        """Ruling 33: run.json holds the bundle hash under bundle_sha256."""
        try:
            with open(os.path.join(self.results, "run.json")) as f:
                rj = json.load(f)
        except (OSError, ValueError) as e:
            self.err("run.json unreadable, no bundle hash: %s" % e)
            return None
        if not isinstance(rj.get("bundle_sha256"), str):
            self.err("run.json has no bundle_sha256")
            return None
        return rj["bundle_sha256"]

    def rerun_of(self):
        """Ruling 25: the interrupted trial this one replaces, from run_all.py's reruns.jsonl."""
        try:
            for rec in twrlib.read_jsonl(os.path.join(self.results, "reruns.jsonl")):
                if rec.get("trial_id") == self.tid:
                    return rec.get("rerun_of")
        except (OSError, ValueError):
            pass
        return None

    def stop_poller(self):
        if "poller" in self.procs and self.T.get("poller_stopped_mono_ns") is None:
            st = self.obs.stop("poller")
            if st:
                self.T["poller_stopped_mono_ns"], self.T["poller_stopped_real_ns"] = st

    def stop_watcher(self):
        if "watcher" in self.procs:
            self.watcher_expected = False
            self.obs.stop("watcher")

    def stop_checker(self):
        if "checker" in self.procs and self.T.get("checker_stopped_mono_ns") is None:
            self.checker_expected = False
            st = self.obs.stop("checker")
            if st:
                self.T["checker_stopped_mono_ns"], self.T["checker_stopped_real_ns"] = st

    def wait_observers_started(self, names, timeout_s=OBS_FIRST_TIMEOUT_S):
        """Ruling 75: every observer has written its first record before the writer starts."""
        t_end = time.monotonic() + timeout_s
        while time.monotonic() < t_end:
            dead = self.obs.dead_now()
            if dead:
                raise RuntimeError("observer failed before the writer started: %s" % "; ".join(dead))
            if all(self.obs.started(n) for n in names):
                return
            time.sleep(0.01)
        missing = [n for n in names if not self.obs.started(n)]
        raise SetupFailure("no first record from %s within %d s" % (", ".join(missing), timeout_s))

    def rclone_version(self):
        r = twrlib.run_cmd([self.rclone, "version"])
        return r["stdout"].splitlines()[0] if r["exit"] == 0 and r["stdout"] else None

    # ------------------------------------------------------------ steps 2..10
    def steps(self):
        s = self.s
        for tool in (self.rclone, shutil.which("fusermount3"), shutil.which("ip"), shutil.which("tc")):
            if not tool or not os.path.exists(tool):
                raise SetupFailure("missing tool: %s" % tool)
        # step 2: heartbeat, server, watcher, checker
        self.obs.start()
        hb = self.spawn("heartbeat", self.py("heartbeat.py") + ["--out", self.p("heartbeat.jsonl"),
                        "--disk-path", os.path.dirname(self.data), "--peak-file", os.path.join(self.rundir, "disk.json")])
        self.obs.add("heartbeat", hb, self.p("heartbeat.jsonl"), lambda r: "seq" in r)
        self.backend = Backend(self.tid, self.rclone, self.remote, os.path.join(self.logs, "serve.log"),
                               self.blog, s, state_cb=self.save_state)
        n = self.backend.n
        self.T["link"] = dict(n)
        try:
            self.backend.setup_link()
        except Exception as e:
            raise SetupFailure(str(e))
        finally:
            self.T["link"]["commands"] = self.backend.link_cmds
        try:
            self.backend.start_server(self.pidfile("serve"))
        except Exception as e:
            raise SetupFailure("server: %s" % e)
        self.T["serve_argv"] = self.backend.serve_argv
        self.T["serve_pids"] = self.backend.pids
        self.need_server = True
        wready = os.path.join(self.rundir, "watcher.ready")
        wp = self.spawn("watcher", self.py("watcher.py") + ["--remote", self.remote, "--out", self.p("events.jsonl"),
                        "--ready-file", wready, "--ack-req", self.ack_req, "--ack-file", self.ack_file])
        self.obs.add("watcher", wp, self.p("events.jsonl"), lambda r: r.get("watch") == "started")
        self.watcher_expected = True
        self.man_ready = os.path.join(self.rundir, "manifest.ready")
        ck = self.spawn("checker", self.py("checker.py") + ["--remote", self.remote, "--trial", self.tid,
                        "--out", self.p("scans.jsonl"), "--manifest", self.p("manifest.jsonl"),
                        "--ready-file", self.man_ready, "--interval-ms", str(s["scan_interval_ms"])])
        self.obs.add("checker", ck, self.p("scans.jsonl"), lambda r: "seq" in r)
        self.checker_expected = True
        self.tail_scans = twrlib.Tail(self.p("scans.jsonl"))
        self.tail_events = twrlib.Tail(self.p("events.jsonl"))
        self.tail_polls = twrlib.Tail(self.p("polls.jsonl"))
        self.wait_for(lambda: os.path.exists(wready), 10, "watcher did not start")
        # step 3: marker test
        self.marker_test()
        # step 4: mount, then poller
        self.mount_port = twrlib.free_port()
        self.start_mount("mount")
        self.T["mount_argv"] = self.mount_argv
        self.T["mount_pid"] = self.mount_pids[0]
        self.T["mount_rc_port"] = self.mount_port
        if self.control == "lie":
            self.proxy_port = twrlib.free_port()
            self.spawn("proxy", self.py("proxy.py") + ["--listen-port", str(self.proxy_port),
                       "--upstream-port", str(self.mount_port), "--t0-file", os.path.join(self.rundir, "t0"),
                       "--forge-s", str(s["hold_s"] + 5), "--out", self.p("proxy.jsonl")])
            self.wait_for(lambda: twrlib.tcp_probe("127.0.0.1", self.proxy_port, 0.2) == "open", 10,
                          "proxy did not start")
            self.T["proxy_port"] = self.proxy_port
        if self.control != "late_read":
            self.start_poller()
        self.write_trial_json()
        # step 5: warm-up through the mount, backend healthy
        self.warmup()
        if self.control != "no_writes":
            self.wait_trial_dir_watched()
        # ruling 75: every observer is running and has written before the writer starts
        # (the poller too, except in late_read)
        self.wait_observers_started([n for n in OBSERVERS if n != "poller" or self.control != "late_read"])
        # step 6: writer prepares the manifest, the checker loads it
        self.start_writer()
        # step 7: backend state
        self.set_backend_state()
        self.write_trial_json()
        # step 8: write
        m, r = twrlib.clocks()
        self.writer_start = (m, r)
        self.T["writer_start_mono_ns"], self.T["writer_start_real_ns"] = m, r
        self.procs["writer"].stdin.write(b"GO\n")
        self.procs["writer"].stdin.flush()
        # steps 9 and 10
        if self.part_b:
            self.loop_part_b()
        else:
            self.loop_part_a()

    def wait_for(self, cond, timeout_s, msg):
        t_end = time.monotonic() + timeout_s
        while time.monotonic() < t_end:
            if cond():
                return
            time.sleep(0.01)
        raise SetupFailure(msg)

    def watcher_sync(self, timeout_s=3.0):
        """Asks the watcher to read every event the kernel holds and to confirm in its ack
        file once all of them are in events.jsonl (findings 22 and 26). Returns the ack
        record, or None if none came in timeout_s."""
        wp = self.procs.get("watcher")
        if wp is None or wp.poll() is not None:
            return None
        self.ack_seq += 1
        n = self.ack_seq
        tmp = self.ack_req + ".tmp"
        with open(tmp, "w") as f:
            f.write("%d\n" % n)
        os.replace(tmp, self.ack_req)
        t_end = time.monotonic() + timeout_s
        next_sig = 0.0
        while time.monotonic() < t_end:
            if time.monotonic() >= next_sig:
                try:
                    os.kill(wp.pid, signal.SIGUSR1)
                except ProcessLookupError:
                    return None
                next_sig = time.monotonic() + 0.5
            try:
                with open(self.ack_file) as f:
                    ack = json.load(f)
            except (OSError, ValueError):
                ack = None
            if isinstance(ack, dict) and isinstance(ack.get("seq"), int) and ack["seq"] >= n:
                return ack
            time.sleep(0.005)
        return None

    def wait_trial_dir_watched(self):
        """Finding 22: the writer starts only after the watcher confirms a watch on the
        trial folder, so no file can land in it unwatched."""
        t_end = time.monotonic() + WATCH_ACK_TIMEOUT_S
        while time.monotonic() < t_end:
            ack = self.watcher_sync(timeout_s=2.0)
            if ack and self.tid in (ack.get("dirs") or []):
                self.T["trial_dir_watch_ack_mono_ns"] = ack.get("ack_mono_ns")
                return
            time.sleep(0.05)
        raise SetupFailure("the watcher has no watch on the trial folder after %d s" % WATCH_ACK_TIMEOUT_S)

    def marker_test(self):
        name = ".twr-marker-%s" % self.tid
        path = os.path.join(self.remote, name)
        m0, r0 = twrlib.clocks()
        with open(path, "wb") as f:
            f.write(b"marker\n")
        time.sleep(0.2)
        m1, r1 = twrlib.clocks()
        os.unlink(path)
        seen = {"create": None, "delete": None}
        t_end = time.monotonic() + 5
        while time.monotonic() < t_end and not (seen["create"] and seen["delete"]):
            for ev in self.tail_events.read():
                self.note_event(ev)
                if ev.get("name") == name and ev.get("dir") == "":
                    if "IN_CREATE" in ev["mask"] and seen["create"] is None:
                        seen["create"] = ev["read_mono_ns"]
                    if "IN_DELETE" in ev["mask"] and seen["delete"] is None:
                        seen["delete"] = ev["read_mono_ns"]
            time.sleep(0.01)
        ok = bool(seen["create"] and seen["delete"])
        self.T["marker"] = {"name": name, "create_mono_ns": m0, "create_real_ns": r0,
                            "delete_mono_ns": m1, "delete_real_ns": r1,
                            "event_create_read_mono_ns": seen["create"], "event_delete_read_mono_ns": seen["delete"]}
        self.T["marker_ok"] = ok
        self.T["marker_delay_ns"] = (seen["create"] - m0) if seen["create"] else None
        if not ok:
            raise SetupFailure("watcher did not log the marker file")

    def start_mount(self, name, ready_s=MOUNT_READY_S):
        s = self.s
        url = "http://%s:8080" % self.backend.n["ns_ip"]
        argv = [self.rclone, "mount", ":webdav,url='%s',vendor=rclone:" % url, self.mnt,
                "--vfs-cache-mode", self.plan["cache_mode"], "--vfs-write-back", "%ds" % int(self.plan["write_back_s"]),
                "--cache-dir", self.cache, "--rc", "--rc-addr", "127.0.0.1:%d" % self.mount_port, "--rc-no-auth",
                "--log-file", os.path.join(self.logs, "mount.log"), "--log-level", s["log_level"]]
        self.mount_argv = argv
        m, r = twrlib.clocks()
        pr = self.spawn(name, argv)
        self.mount_pids.append(pr.pid)
        twrlib.write_ctx(self.ctxfile, self.tid, pr.pid)
        rc = twrlib.RcClient("127.0.0.1", self.mount_port, 1.0)
        t_end = time.monotonic() + ready_s
        last = None
        try:
            while time.monotonic() < t_end:
                if pr.poll() is not None:
                    raise SetupFailure("mount exited at start, code %s" % pr.returncode)
                if twrlib.mount_present(self.mnt):
                    res = rc.call("core/pid")
                    if res["ok"]:
                        m2, r2 = twrlib.clocks()
                        rec = {"name": name, "pid": pr.pid, "start_mono_ns": m, "start_real_ns": r,
                               "ready_mono_ns": m2, "ready_real_ns": r2, "rc_core_pid": res["body"]}
                        self.T.setdefault("mounts", []).append(rec)
                        self.need_mount = name          # ruling 103
                        return pr
                    last = res["error"]
                time.sleep(0.02)
        finally:
            rc.close()
        raise SetupFailure("mount not ready in %d s: %s" % (ready_s, last))

    def start_poller(self, name="poller", out=None, tag=None, cycle_start=0):
        port = self.proxy_port if self.control == "lie" else self.mount_port
        argv = self.py("poller.py") + ["--port", str(port), "--out", out or self.p("polls.jsonl"),
                                       "--interval-ms", str(self.s["poll_interval_ms"]),
                                       "--timeout-ms", str(self.s["poll_timeout_ms"]),
                                       "--cycle-start", str(cycle_start)]
        if tag:
            argv += ["--tag", tag]
        pr = self.spawn(name, argv)
        if tag:
            self.obs.add(name, pr, out, lambda r, t=tag: r.get("kind") == t and "cycle" in r)
        else:
            self.obs.add(name, pr, out or self.p("polls.jsonl"), lambda r: "cycle" in r)
        if name == "poller":
            self.poller_started = twrlib.clocks()
            self.T["poller_start_mono_ns"], self.T["poller_start_real_ns"] = self.poller_started
        return pr

    def warmup(self):
        w = {}
        m, r = twrlib.clocks()
        w["start_mono_ns"], w["start_real_ns"] = m, r
        try:
            if self.control == "no_writes":
                # Nothing may be written in this control, so the warm-up only lists the mount.
                w["listing"] = sorted(os.listdir(self.mnt))
                w["action"] = "listdir mount root"
            else:
                d = os.path.join(self.mnt, self.tid)
                os.mkdir(d)
                m1, r1 = twrlib.clocks()
                w["mkdir_end_mono_ns"], w["mkdir_end_real_ns"] = m1, r1
                w["listing"] = sorted(os.listdir(d))
                w["action"] = "mkdir and listdir trial folder"
            ok = True
        except OSError as e:
            ok = False
            w["error"] = "%s: %s" % (type(e).__name__, e)
        m, r = twrlib.clocks()
        w["end_mono_ns"], w["end_real_ns"] = m, r
        self.T["warmup"] = w
        self.T["warmup_ok"] = ok
        if not ok:
            raise SetupFailure("warm-up failed: %s" % w["error"])

    def start_writer(self):
        workload = "none" if self.control == "no_writes" else self.plan["workload"]
        notify = []
        if "proxy" in self.procs:
            notify.append(self.procs["proxy"].pid)
        if "poller" in self.procs:
            notify.append(self.procs["poller"].pid)
        argv = self.py("writer.py") + ["--mnt", self.mnt, "--trial", self.tid, "--workload", workload,
                                       "--seed", str(self.plan["seed"]), "--manifest", self.p("manifest.jsonl"),
                                       "--log", self.p("writer.jsonl"), "--t0-file", os.path.join(self.rundir, "t0"),
                                       "--notify-pids", ",".join(str(x) for x in notify)]
        self.T["writer_argv"] = argv
        self.T["writer_workload_run"] = workload
        m, r = twrlib.clocks()
        pr = self.spawn("writer", argv, stdout=subprocess.PIPE, stdin=subprocess.PIPE)
        os.set_blocking(pr.stdout.fileno(), False)
        t_end = time.monotonic() + PREPARE_TIMEOUT_S
        while time.monotonic() < t_end:
            for line in self.writer_lines():
                if line.startswith("READY"):
                    m2, r2 = twrlib.clocks()
                    self.T["manifest_files"] = int(line.split()[1])
                    self.T["writer_prepare"] = {"start_mono_ns": m, "start_real_ns": r,
                                                "end_mono_ns": m2, "end_real_ns": r2}
                    with open(self.man_ready, "w") as f:
                        f.write("%d %d\n" % (m2, r2))
                    return
            if pr.poll() is not None:
                raise SetupFailure("writer exited while preparing, code %s" % pr.returncode)
            time.sleep(0.01)
        raise SetupFailure("writer did not prepare in %d s" % PREPARE_TIMEOUT_S)

    def writer_lines(self):
        pr = self.procs.get("writer")
        if pr is None or pr.stdout is None:
            return []
        try:
            data = os.read(pr.stdout.fileno(), 65536)
        except BlockingIOError:
            data = b""
        except OSError:
            data = b""
        self.writer_buf += data
        out = []
        while b"\n" in self.writer_buf:
            line, self.writer_buf = self.writer_buf.split(b"\n", 1)
            out.append(line.decode("utf-8", "replace"))
        return out

    def set_backend_state(self):
        b = self.plan["backend"]
        if b == "stopped":
            self.need_server = False                    # ruling 103: a planned outage
            self.backend.stop_server(why="backend state stopped")
            try:
                self.backend.confirm_refused()
            except RuntimeError as e:
                raise SetupFailure(str(e))
        elif b == "slow":
            sl = self.s["slow_link"]
            try:
                self.backend.netem_set(sl["delay_ms"], sl["rate_mbit"], sl.get("limit"))
            except RuntimeError as e:
                raise SetupFailure(str(e))
            self.netem_set = True
            self.T["netem"] = self.backend.netem_cmds
        elif b != "healthy":
            raise SetupFailure("unknown backend %r" % b)
        if b != "slow":
            self.T["netem"] = None

    # ------------------------------------------------------------ live loop pieces
    def note_event(self, ev):
        if "read_mono_ns" in ev:
            self.last_event_read = ev["read_mono_ns"]

    def read_scans(self):
        if not hasattr(self, "tail_scans"):
            return
        for sc in self.tail_scans.read():
            if "seq" in sc:
                self.last_scan_seq = max(self.last_scan_seq, sc["seq"])
            self.last_scan_end = sc.get("end_mono_ns")
            self.note_scan_errors(sc, "scans.jsonl")
            if sc.get("expected") is None:
                self.complete_since = None
                continue
            if sc.get("complete"):
                if self.complete_since is None:
                    self.complete_since = sc["end_mono_ns"]   # U of this run of complete scans
            else:
                self.complete_since = None

    def note_scan_errors(self, sc, where):
        """Ruling 40: a scan that could not read a file is a measurement error."""
        if sc.get("read_errors"):
            if not self.scan_read_errors:
                self.err("a scan in %s could not read a file (seq %s): %s" % (
                    where, sc.get("seq"), (sc.get("read_error_detail") or [None])[0]))
            self.scan_read_errors += 1

    def complete_for(self, now):
        """Seconds the remote has been complete in every scan, counted from
        max(U, t0). None if not complete now."""
        if self.complete_since is None or self.t0 is None:
            return None
        return (now - max(self.complete_since, self.t0[0])) / 1e9

    def check_writer(self):
        for line in self.writer_lines():
            if line.startswith("T0 ") and self.t0 is None:
                _, m, r = line.split()
                self.t0 = (int(m), int(r))
                self.T["t0_mono_ns"], self.T["t0_real_ns"] = self.t0
                rm, rr = twrlib.clocks()
                self.T["t0_seen_by_runner_mono_ns"] = rm
            elif line.startswith("FAILED"):
                self.writer_failed = line[7:]
            elif line.startswith("HARNESS"):
                self.writer_harness_failed = line[8:]
        pr = self.procs.get("writer")
        if pr is not None and not self.writer_done and pr.poll() is not None:
            self.writer_done = True
            self.T["writer_exit"] = pr.returncode
            for line in self.writer_lines():
                if line.startswith("T0 ") and self.t0 is None:
                    _, m, r = line.split()
                    self.t0 = (int(m), int(r))
                    self.T["t0_mono_ns"], self.T["t0_real_ns"] = self.t0
                elif line.startswith("FAILED"):
                    self.writer_failed = line[7:]
                elif line.startswith("HARNESS"):
                    self.writer_harness_failed = line[8:]
            # Finding 25: writer_error is only for a reported file-operation error. A writer
            # that ended any other way is a harness failure.
            if pr.returncode != 0 and self.writer_failed is None and self.writer_harness_failed is None:
                self.writer_harness_failed = "writer exit code %s with no file error reported" % pr.returncode

    def tick(self):
        """Things that happen on schedule whatever else is going on."""
        now = twrlib.mono()
        self.check_writer()
        self.read_scans()
        for ev in self.tail_events.read():
            self.note_event(ev)
        if self.plan["backend"] == "stopped" and self.restored is None and self.writer_start \
                and not self.restore_failed:
            due = self.writer_start[0] + int(self.s["writer_timeout_s"] * 1e9)
            if self.t0 is not None:
                due = min(due, self.t0[0] + int(self.s["outage_s"] * 1e9))
            self.restore_due = due
            if now >= due:
                self.restore_server("schedule")
        # ruling 103: the mount and the server stay alive whenever the plan needs them
        self.check_mount_and_server()
        # ruling 75: every observer that is still needed must still be running
        dead = self.obs.dead_now()
        if dead:
            raise RuntimeError("observer stopped: %s" % "; ".join(dead))
        px = self.procs.get("proxy")
        if px is not None and self.T.get("proxy_stopped") is None and px.poll() is not None:
            raise RuntimeError("proxy stopped (exit %s)" % px.returncode)
        return now

    def check_mount_and_server(self):
        """Ruling 103 (finding 56): an unexpected death of the mount process or of the server
        while the trial needs them ends the trial as harness_error. tick() runs this many times
        a second in every waiting loop."""
        if self.need_mount:
            pr = self.procs.get(self.need_mount)
            if pr is not None and pr.poll() is not None:
                name, self.need_mount = self.need_mount, None
                raise RuntimeError("the %s process exited (code %s) while the trial needed it (ruling 103)"
                                   % (name, pr.returncode))
        if self.need_server and self.backend is not None and not self.backend.server_alive():
            self.need_server = False
            raise RuntimeError("the server process exited while the trial needed it (ruling 103)")

    def restore_server(self, why, raise_on_fail=True):
        """Ruling 42: backend_restored_* is set only after the server answered. If it
        cannot be restored the trial ends as harness_error (finding 8)."""
        if self.restored is not None or self.restore_failed:
            return
        try:
            self.backend.start_server(self.pidfile("serve"))
        except Exception as e:
            self.restore_failed = True
            fm, fr = twrlib.clocks()
            self.T["backend_restore_failed"] = {"why": why, "error": "%s: %s" % (type(e).__name__, e),
                                                "mono_ns": fm, "real_ns": fr}
            self.T["serve_pids"] = self.backend.pids
            self.save_state()
            self.harness_fail("server restore failed (%s): %s" % (why, e))
            if raise_on_fail:
                raise RuntimeError("server restore failed: %s" % e)
            return
        m, r = twrlib.clocks()
        self.restored = (m, r)
        self.need_server = True                         # ruling 103
        self.T["backend_restored_mono_ns"], self.T["backend_restored_real_ns"] = m, r
        self.T["backend_restored_why"] = why
        self.T["serve_pids"] = self.backend.pids
        self.save_state()

    def writer_end_check(self, now):
        """Returns True if the trial must end because of the writer."""
        limit = self.writer_start[0] + int(self.s["writer_timeout_s"] * 1e9)
        if self.t0 is None and now >= limit:
            self.check_writer()     # finding 47: a completion report already in the pipe counts
        if self.writer_harness_failed is not None and self.writer_done and self.writer_failed is None:
            self.ended_by = "error"
            self.harness_fail("writer process failed: %s" % self.writer_harness_failed)
            if self.plan["backend"] == "stopped":
                self.restore_server("writer failed", raise_on_fail=False)
            return True
        if self.writer_failed is not None and self.writer_done:
            return self.end_on_file_error(limit)
        # Finding 25: compare the writer's own completion time with its deadline, not the
        # moment the runner happened to see it. Finding 47: a writer that finished in time may
        # report a moment after the limit, so its report is awaited (the restore schedule goes
        # on in tick) and judged by its own clock.
        if self.t0 is None and now >= limit:
            t_end = now + int(WRITER_GRACE_S * 1e9)
            while twrlib.mono() < t_end and not self.writer_done and self.t0 is None:
                self.tick()
                time.sleep(0.05)
            self.check_writer()
            # Ruling 105 (finding 58): a writer process that failed during the grace time is a
            # harness_error, never a writer_timeout.
            if self.grace_process_failure():
                return True
            if self.writer_failed is not None and self.writer_done:
                return self.end_on_file_error(limit)
            if self.t0 is not None and self.t0[0] <= limit:
                rm = twrlib.mono()
                self.T["writer_t0_seen_after_limit_mono_ns"] = rm
                self.T["writer_t0_after_restore"] = self.restored is not None and self.restored[0] <= rm
                return False
        if (self.t0 is None and now >= limit) or (self.t0 is not None and self.t0[0] > limit):
            self.end_state = "writer_timeout"
            self.ended_by = "error"
            self.err("writer did not finish in %ss" % self.s["writer_timeout_s"])
            if self.plan["backend"] == "stopped":
                self.restore_server("writer timeout", raise_on_fail=False)
            # Let it finish if it can, then end it.
            t_end = now + int(WRITER_GRACE_S * 1e9)
            while twrlib.mono() < t_end and not self.writer_done:
                self.tick()
                time.sleep(0.05)
            self.check_writer()
            if self.grace_process_failure():           # ruling 105
                return True
            if not self.writer_done:
                self.kill_writer()
            self.T["writer_finished_in_grace"] = self.t0 is not None
            return True
        return False

    def end_on_file_error(self, limit):
        """Ruling 133: a reported file error is judged by the writer's own clock, whenever the
        runner saw it. At or before the limit it is a writer_error, after it a writer_timeout."""
        ends = [r["end_mono_ns"] for r in twrlib.read_jsonl(self.p("writer.jsonl"))
                if r.get("error") not in (None, "") and isinstance(r.get("end_mono_ns"), int)] \
            if os.path.exists(self.p("writer.jsonl")) else []
        late = bool(ends) and max(ends) > limit
        self.ended_by = "error"
        if late:
            self.end_state = "writer_timeout"
            self.err("writer did not finish in %ss; it reported a file error after that: %s"
                     % (self.s["writer_timeout_s"], self.writer_failed))
            self.T["writer_finished_in_grace"] = False
        else:
            self.end_state = "writer_error"
            self.err("writer error: %s" % self.writer_failed)
        if self.plan["backend"] == "stopped":
            self.restore_server("writer timeout" if late else "writer failed", raise_on_fail=False)
        return True

    def grace_process_failure(self):
        """Ruling 105: the writer process ended during the grace time without a file error
        report. The trial ends as harness_error."""
        if self.writer_done and self.writer_harness_failed is not None and self.writer_failed is None:
            self.ended_by = "error"
            self.harness_fail("writer process failed during the grace time after its limit: %s"
                              % self.writer_harness_failed)
            if self.plan["backend"] == "stopped":
                self.restore_server("writer failed", raise_on_fail=False)
            return True
        return False

    def kill_writer(self):
        pr = self.procs.get("writer")
        if pr is None or pr.poll() is not None:
            return
        try:
            os.killpg(pr.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        try:
            pr.wait(timeout=30)
            self.T["writer_killed"] = True
        except subprocess.TimeoutExpired:
            self.err("writer did not die after SIGKILL (stuck in the kernel?)")
            self.T["writer_killed"] = "stuck"
        # INTERFACE.md, writer.jsonl: the last line is t0 or failed. A killed writer
        # cannot write it, so the harness does, and says so.
        m, r = twrlib.clocks()
        wl = twrlib.Jsonl(self.p("writer.jsonl"))
        wl.write({"writer": None, "op": "failed", "error": "writer ended by the harness with SIGKILL "
                  "(writer_killed=%s)" % self.T["writer_killed"], "mono_ns": m, "real_ns": r,
                  "by": "run_trial.py"})
        wl.close()

    # ------------------------------------------------------------ Part A and controls
    def loop_part_a(self):
        s = self.s
        late = self.control == "late_read"
        while True:
            now = self.tick()
            if self.writer_end_check(now):
                return
            if self.t0 is None:
                time.sleep(0.01)
                continue
            deadline = self.t0[0] + int(s["deadline_s"] * 1e9)
            if late:
                deadline += int((LATE_READ_WAIT_S + s["tail_s"]) * 1e9)
            restored_ok = self.plan["backend"] != "stopped" or self.restored is not None
            cf = self.complete_for(now)
            if late and "poller" not in self.procs:
                if restored_ok and cf is not None and cf >= LATE_READ_WAIT_S:
                    self.start_poller()
                    self.T["late_read_poller_after_complete_s"] = cf
            elif restored_ok and cf is not None and cf >= s["tail_s"]:
                if self.control == "no_writes" and now - self.t0[0] < NO_WRITES_WATCH_S * 1e9:
                    pass
                elif not late or (now - self.poller_started[0]) / 1e9 >= s["tail_s"]:
                    self.ended_by = "complete_tail"
                    return
            if now >= deadline:
                self.ended_by = "deadline"
                return
            time.sleep(0.01)

    # ------------------------------------------------------------ Part B
    def eval_polls(self, deadline=None):
        """Live check of the one signal under test (plan definitions).
        Returns (cycle, recv_mono_ns) of the firing poll, or None.

        Ruling 38: a reading received after the deadline is not a firing; it stays in
        polls.jsonl as evidence. Finding 20: only real whole-number counters count, and
        core/stats shows no transfer only by an absent field or an empty list."""
        sig = self.plan["signal"]
        hold = int(self.s["hold_s"] * 1e9)
        gap = int(self.s["max_gap_ms"] * 1e6)
        for rec in self.tail_polls.read():
            if self.t0 is None or rec["send_mono_ns"] < self.t0[0]:
                continue
            if deadline is not None and rec["recv_mono_ns"] > deadline:
                self.late_polls += 1
                continue
            c = self.cycles.setdefault(rec["cycle"], {})
            c[rec["call"]] = rec
            if rec["call"] == "vfs/stats":
                dc = (rec.get("body") or {}).get("diskCache") if rec["ok"] else None
                s1 = zero_counter(dc, "uploadsQueued")
                s2 = s1 and zero_counter(dc, "uploadsInProgress")
                s3 = s2 and zero_counter(dc, "erroredFiles")
                if sig == "S1" and s1:
                    return rec["cycle"], rec["recv_mono_ns"]
                if sig == "S2" and s2:
                    return rec["cycle"], rec["recv_mono_ns"]
                if sig == "S4":
                    if s3:
                        if self.s4_run_start is None or (rec["recv_mono_ns"] - self.s4_last_recv) > gap:
                            self.s4_run_start = rec["recv_mono_ns"]
                        self.s4_last_recv = rec["recv_mono_ns"]
                        if rec["recv_mono_ns"] - self.s4_run_start >= hold:
                            return rec["cycle"], rec["recv_mono_ns"]
                    else:
                        self.s4_run_start = None
                        self.s4_last_recv = None
            if sig == "S6" and "vfs/stats" in c and "core/stats" in c:
                vs, cs = c["vfs/stats"], c["core/stats"]
                dc = (vs.get("body") or {}).get("diskCache") if vs["ok"] else None
                s2 = zero_counter(dc, "uploadsQueued") and zero_counter(dc, "uploadsInProgress")
                no_tr = bool(cs["ok"]) and no_transfer(cs.get("body"))
                if s2 and no_tr and not c.get("_s6_done"):
                    c["_s6_done"] = True
                    return rec["cycle"], max(vs["recv_mono_ns"], cs["recv_mono_ns"])
        return None

    def loop_part_b(self):
        s = self.s
        sig = self.plan["signal"]
        while True:
            now = self.tick()
            if self.writer_end_check(now):
                return
            if self.t0 is None:
                time.sleep(0.005)
                continue
            deadline = self.t0[0] + int(s["deadline_s"] * 1e9)
            if sig == "S0":
                self.fired = (None, self.t0[0])
            else:
                f = self.eval_polls(deadline)
                if f:
                    self.fired = f
            if self.fired:
                self.T["late_polls_not_counted"] = self.late_polls
                self.do_cut()
                self.ended_by = "cut"
                return
            if now >= deadline and self.deadline_drain_until is None:
                # a call sent before the deadline may still be on its way; it counts only
                # if its reply was received by the deadline (ruling 38)
                self.deadline_drain_until = now + int((s["poll_timeout_ms"] + 200) * 1e6)
            if self.deadline_drain_until is not None and now >= self.deadline_drain_until:
                self.T["late_polls_not_counted"] = self.late_polls
                self.cut = self.not_fired_cut()
                self.ended_by = "deadline"
                return
            time.sleep(0.005)

    def not_fired_cut(self, note=None):
        """Finding 50, rulings 61 and 68: when the signal did not fire, every field after
        "fired" is null (the planned action is in trial.json)."""
        c = {"signal": self.plan.get("signal"), "fired": False, "fired_cycle": None, "fired_recv_mono_ns": None,
             "cut_action": None, "action_start_mono_ns": None, "action_end_mono_ns": None, "action_exit": None,
             "action_error": None, "mount_gone_mono_ns": None, "process_gone_mono_ns": None,
             "forced_after_s": None, "server_idle_mono_ns": None, "server_idle_cycle": None,
             "complete_after_cut": None, "restarted": None, "complete_after_restart": None}
        if note:
            c["note"] = note
        return c

    def do_cut(self):
        """The cut. The action runs without blocking this loop (finding 9): the restore
        schedule, the server polls (from the cut, in their own thread) and the process and
        mount observations all go on while fusermount3 -u is still running."""
        action = self.plan["cut_action"]
        mp = self.procs["mount"]
        c = {"signal": self.plan["signal"], "fired": True, "fired_cycle": self.fired[0],
             "fired_recv_mono_ns": self.fired[1], "cut_action": action,
             "action_start_mono_ns": None, "action_end_mono_ns": None, "action_exit": None,
             "action_error": None, "mount_gone_mono_ns": None, "process_gone_mono_ns": None,
             "forced_after_s": None, "server_idle_mono_ns": None, "server_idle_cycle": None,
             "complete_after_cut": None, "restarted": None, "complete_after_restart": None}
        self.cut = c
        self.sp = ServerPolls(self.backend.n["ns_ip"], SERVE_RC_PORT, self.s["poll_timeout_ms"] / 1000.0,
                              self.s["poll_interval_ms"] / 1000.0, self.p("serverpolls.jsonl"))
        sm, _ = twrlib.clocks()
        c["serverpolls_start_mono_ns"] = sm
        self.sp.start()
        # Ruling 132: the mount must still be alive at the moment of the cut. One that died by
        # itself after the last tick is a harness_error, not a cut.
        self.check_mount_and_server()
        self.need_mount = None                          # ruling 103: the cut ends the mount on purpose
        am, ar = twrlib.clocks()
        c["action_start_mono_ns"], c["action_start_real_ns"] = am, ar
        uproc = None
        try:
            if action == "kill":
                os.kill(mp.pid, signal.SIGKILL)
                c["action_exit"] = 0
            elif action == "term":
                os.kill(mp.pid, signal.SIGTERM)
                c["action_exit"] = 0
            elif action == "unmount":
                uproc = subprocess.Popen(["fusermount3", "-u", self.mnt], stdin=subprocess.DEVNULL,
                                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                c["action_argv"] = ["fusermount3", "-u", self.mnt]
            else:
                raise RuntimeError("unknown cut action %r" % action)
        except Exception as e:
            c["action_error"] = "%s: %s" % (type(e).__name__, e)
        if uproc is None:
            em, er = twrlib.clocks()
            c["action_end_mono_ns"], c["action_end_real_ns"] = em, er
        # wait for the action, the process and the mount point
        lazy = None          # fusermount3 -uz, run without blocking this loop (finding 45)
        lazy_start = None
        while True:
            self.tick()
            now = twrlib.mono()
            if uproc is not None and c["action_end_mono_ns"] is None:
                if uproc.poll() is not None:
                    em, er = twrlib.clocks()
                    c["action_end_mono_ns"], c["action_end_real_ns"] = em, er
                    c["action_exit"] = uproc.returncode
                    try:
                        err = uproc.stderr.read().decode("utf-8", "replace").strip()
                    except (OSError, ValueError):
                        err = ""
                    if uproc.returncode != 0:
                        c["action_error"] = err or "exit %s" % uproc.returncode
                elif now - am > CUT_FORCE_AFTER_S * 1e9:
                    uproc.kill()
                    uproc.wait(timeout=10)
                    em, er = twrlib.clocks()
                    c["action_end_mono_ns"], c["action_end_real_ns"] = em, er
                    c["action_exit"] = None
                    c["action_error"] = "fusermount3 -u had not returned after %d s; ended" % CUT_FORCE_AFTER_S
            if c["process_gone_mono_ns"] is None and mp.poll() is not None:
                c["process_gone_mono_ns"] = now
                c["mount_exit_code"] = mp.returncode
            if c["mount_gone_mono_ns"] is None and not twrlib.mount_present(self.mnt):
                c["mount_gone_mono_ns"] = now
            if c["process_gone_mono_ns"] is not None and c["mount_gone_mono_ns"] is not None \
                    and c["action_end_mono_ns"] is not None:
                break
            if lazy is not None and "lazy_unmount" not in c:
                self.lazy_done(c, lazy, lazy_start, now)
            if c["process_gone_mono_ns"] is not None and c["mount_gone_mono_ns"] is None and lazy is None:
                if action == "kill" or c["forced_after_s"] is not None or now - c["process_gone_mono_ns"] > 2e9:
                    lazy_start = twrlib.mono()
                    lazy = subprocess.Popen(["fusermount3", "-uz", self.mnt], stdin=subprocess.DEVNULL,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                    continue
            if c["process_gone_mono_ns"] is None and now - am > CUT_FORCE_AFTER_S * 1e9 and action != "kill":
                os.kill(mp.pid, signal.SIGKILL)
                c["forced_after_s"] = CUT_FORCE_AFTER_S
                c["forced_mono_ns"] = twrlib.mono()
            if now - am > (CUT_FORCE_AFTER_S + 60) * 1e9:
                # ruling 43: the harness could not see the mount go
                self.harness_fail("mount process or mount point did not go within %d s" % (CUT_FORCE_AFTER_S + 60))
                break
            time.sleep(0.005)
        if c["action_end_mono_ns"] is None:
            c["action_end_mono_ns"], c["action_end_real_ns"] = twrlib.clocks()
        while lazy is not None and "lazy_unmount" not in c:      # its record, without blocking
            self.tick()
            self.lazy_done(c, lazy, lazy_start, twrlib.mono())
            if "lazy_unmount" not in c:
                time.sleep(0.005)
        self.stop_poller()
        # server idle: no active transfer on the server and no event in remote/ for quiet_s.
        # The checker keeps scanning until then (ruling 23).
        self.wait_server_idle(c, am)
        self.stop_checker()
        self.read_scans()
        done, summary, files = self.final_scan()
        if done is None:
            return
        c["complete_after_cut"] = bool(done["complete"])
        c["restarted"] = False
        c["complete_after_restart"] = None
        if not done["complete"] and not done.get("read_errors"):
            self.restart_after_cut(c)

    def cache_rows(self, cache_errors):
        """Ruling 109 (finding 62): one listing row for everything under cache/, with its size
        and times. A folder that could not be listed or a file that could not be stat'ed still
        gets its row, with the times null and a non-null error (ruling 89)."""
        rows = []
        if not os.path.isdir(self.cache):
            cache_errors.append("cache folder %s is not there" % self.cache)
            rows.append({"path": ".", "dir": None, "size": None, "mtime_ns": None, "ctime_ns": None,
                         "atime_ns": None, "error": "list: the cache folder is not there"})
            return rows

        def walk_error(e):
            rel = os.path.relpath(getattr(e, "filename", None) or self.cache, self.cache).replace(os.sep, "/")
            cache_errors.append("list %s: %s" % (rel, e))
            rows.append({"path": rel, "dir": True, "size": None, "mtime_ns": None, "ctime_ns": None,
                         "atime_ns": None, "error": "list: %s" % e})
        for root, dirs, files in os.walk(self.cache, onerror=walk_error):
            dirs.sort()
            for nm in sorted(dirs + files):
                ap = os.path.join(root, nm)
                rel = os.path.relpath(ap, self.cache).replace(os.sep, "/")
                try:
                    st = os.lstat(ap)
                except OSError as e:
                    cache_errors.append("lstat %s: %s" % (rel, e))
                    rows.append({"path": rel, "dir": None, "size": None, "mtime_ns": None, "ctime_ns": None,
                                 "atime_ns": None, "error": "lstat: %s" % e})
                    continue
                rows.append({"path": rel, "dir": os.path.isdir(ap) and not os.path.islink(ap),
                             "size": st.st_size, "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns,
                             "atime_ns": st.st_atime_ns})
        return rows

    def idle_reply(self, res, gone):
        return bool(res.get("ok")) and no_transfer(res.get("body")) and res["send_mono_ns"] >= gone \
            and self.backend.server_alive()

    def lazy_done(self, c, lazy, lazy_start, now):
        """Records fusermount3 -uz in cut.json once it has returned, or ends it after
        LAZY_UNMOUNT_LIMIT_S (finding 45: it never blocks the trial's loop)."""
        if lazy.poll() is None and now - lazy_start <= LAZY_UNMOUNT_LIMIT_S * 1e9:
            return
        timed_out = lazy.poll() is None
        if timed_out:
            lazy.kill()
            try:
                lazy.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        try:
            lerr = lazy.stderr.read().decode("utf-8", "replace")[-4000:] if lazy.stderr else ""
        except (OSError, ValueError):
            lerr = ""
        if timed_out:
            lerr += " [ended after %d s]" % LAZY_UNMOUNT_LIMIT_S
        c["lazy_unmount"] = {"argv": ["fusermount3", "-uz", self.mnt],
                             "exit": None if timed_out else lazy.returncode, "stderr": lerr,
                             "start_mono_ns": lazy_start, "end_mono_ns": twrlib.mono()}

    def wait_server_idle(self, c, cut_mono):
        """Rulings 72 and 76 (findings 26 and 35). The server is idle only when its NEWEST
        reply says so: the poll thread is paused so that no newer reply can exist, the reply
        was sent after the cut action ended and the mount and its process were gone, and a
        fresh acknowledgment from the watcher (asked for after that reply) shows no event in
        remote/ for quiet_s up to the reply. A newer busy or failed reply, or a newer event,
        means it is not idle yet. cut.json names the reply by its cycle."""
        quiet = int(self.s["quiet_s"] * 1e9)
        cap = cut_mono + int(self.s["deadline_s"] * 1e9)
        c["server_idle_mono_ns"] = None
        c["server_idle_cycle"] = None
        acks = 0
        gone = max(x for x in (c.get("action_end_mono_ns"), c.get("mount_gone_mono_ns"),
                               c.get("process_gone_mono_ns"), cut_mono) if x is not None)
        newest = None
        try:
            while True:
                self.tick()
                now = twrlib.mono()
                if now > cap:
                    self.harness_fail("server not idle within deadline_s after the cut")
                    break
                if self.sp.error:
                    self.harness_fail("server polls failed: %s" % self.sp.error)
                    break
                got = self.sp.take()
                if got:
                    newest = got[-1]
                if newest is not None and self.idle_reply(newest, gone):
                    for ev in self.tail_events.read():
                        self.note_event(ev)
                    last_ev = max(self.last_event_read or 0, c["action_end_mono_ns"])
                    if newest["recv_mono_ns"] - last_ev >= quiet:
                        accepted = False
                        if not self.sp.pause():
                            self.err("server poll thread did not pause; trying again")
                        else:
                            try:
                                later = self.sp.take()
                                if later:
                                    newest = later[-1]      # judge the newest one on the next round
                                else:
                                    ack = self.watcher_sync()
                                    if ack is None:
                                        self.err("watcher did not acknowledge in time; trying again")
                                    else:
                                        acks += 1
                                        for ev in self.tail_events.read():
                                            self.note_event(ev)
                                        last_ev = max(self.last_event_read or 0,
                                                      ack.get("last_event_read_mono_ns") or 0,
                                                      c["action_end_mono_ns"])
                                        if newest["recv_mono_ns"] - last_ev >= quiet:
                                            c["server_idle_mono_ns"] = newest["recv_mono_ns"]
                                            c["server_idle_cycle"] = newest.get("cycle")
                                            c["server_idle_ack_mono_ns"] = ack.get("ack_mono_ns")
                                            accepted = True
                            finally:
                                if not accepted:
                                    self.sp.resume()
                        if accepted:
                            break
                time.sleep(0.02)
        finally:
            c["server_idle_acks"] = acks
            self.sp.finish()

    def restart_after_cut(self, c):
        s = self.s
        # 1. save the cache state
        cs = self.p("cache_state")
        os.makedirs(cs, exist_ok=True)
        # Ruling 76: a cache record that could not be listed or read is a harness error.
        cache_errors = []
        meta = os.path.join(self.cache, "vfsMeta")
        rows = self.cache_rows(cache_errors)
        # Copy the vfsMeta files the listing names, and only those, so that the listing and the
        # copies agree in both directions (ruling 109). rclone names its top folder like
        # ":webdav{AbCdE}"; ':' and other characters Windows cannot store are written as %XX so
        # that the collector on the PC can save the files.
        dst_meta = os.path.join(cs, "vfsMeta")
        os.makedirs(dst_meta, exist_ok=True)
        for row in rows:
            parts = row["path"].split("/")
            if parts[0] != "vfsMeta" or len(parts) < 2 or row.get("error") is not None:
                continue
            dst = os.path.join(dst_meta, *[win_safe(x) for x in parts[1:]])
            if row["dir"]:
                os.makedirs(dst, exist_ok=True)
                continue
            src = os.path.join(self.cache, *parts)
            try:
                if os.path.islink(src):
                    raise OSError("a symbolic link, not copied")
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.copy2(src, dst)
                if os.path.getsize(dst) != row["size"]:
                    raise OSError("the copy has %d bytes, the listing %d" % (os.path.getsize(dst), row["size"]))
            except OSError as e:
                row["error"] = "copy: %s" % e           # ruling 109: the row carries the failure
                cache_errors.append("copy %s: %s" % (row["path"], e))
        lst = twrlib.Jsonl(os.path.join(cs, "listing.jsonl"))
        for row in rows:
            lst.write(row)
        lst.close()
        self.T["cache_state_vfsmeta_present"] = os.path.isdir(meta)
        if cache_errors:
            self.T["cache_state_errors"] = cache_errors[:20]
            self.harness_fail("cache records could not be listed or read (%d): %s" % (len(cache_errors), cache_errors[0]))
        self.T["cache_state_name_encoding"] = "characters <>:\"\\|?* and % in vfsMeta names written as %XX"
        # rclone makes its cache folders 0700; the collector reads as a normal user
        for root, dirs, files in os.walk(cs):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o755)
            for f in files:
                if not os.path.islink(os.path.join(root, f)):
                    os.chmod(os.path.join(root, f), 0o644)
        os.chmod(cs, 0o755)
        # 2. server up, mount again with the same flags and cache folder
        if self.plan["backend"] == "stopped" and self.restored is None:
            self.restore_server("before restart after cut", raise_on_fail=False)
        if not self.backend.server_alive():
            # Ruling 103: the server was needed alive; an unexpected death is a harness error.
            self.harness_fail("the server was not alive before the restart (ruling 103)")
            c["restarted"] = False
            return
        rpath = self.p("restart.jsonl")
        m, r = twrlib.clocks()
        c["restart_start_mono_ns"], c["restart_start_real_ns"] = m, r
        try:
            pr = self.start_mount("mount2", ready_s=RESTART_READY_S)   # ruling 131
        except SetupFailure as e:
            self.harness_fail("restart mount failed: %s" % e)
            c["restarted"] = False
            return
        c["restarted"] = True
        c["restart_mount_pid"] = pr.pid
        c["restart_mount_argv"] = self.mount_argv
        self.start_poller("poller2", out=rpath, tag="poll", cycle_start=0)
        ck2 = self.spawn("checker2", self.py("checker.py") + ["--remote", self.remote, "--trial", self.tid,
                         "--out", rpath, "--manifest", self.p("manifest.jsonl"), "--ready-file", self.man_ready,
                         "--interval-ms", str(s["scan_interval_ms"]), "--tag", "scan"])
        self.obs.add("checker2", ck2, rpath, lambda r: r.get("kind") == "scan" and "seq" in r)
        tail = twrlib.Tail(rpath)
        t_end = twrlib.mono() + int(s["restart_deadline_s"] * 1e9)
        c["complete_seen_in_restart_mono_ns"] = None
        while twrlib.mono() < t_end:
            self.tick()
            for rec in tail.read():
                if rec.get("kind") == "scan":
                    self.note_scan_errors(rec, "restart.jsonl")
                if rec.get("kind") == "scan" and rec.get("complete"):
                    c["complete_seen_in_restart_mono_ns"] = rec["end_mono_ns"]
            # Ruling 104 (finding 57): the restart is accepted as complete only after both
            # restart observers have written a first record.
            if c["complete_seen_in_restart_mono_ns"] and self.obs.started("poller2") \
                    and self.obs.started("checker2"):
                break
            time.sleep(0.02)
        self.need_mount = None                          # ruling 103: the restart mount is stopped on purpose
        self.obs.stop("poller2")
        c["restart_mount_stop"] = self.stop_mount("mount2")
        self.obs.stop("checker2")
        for rec in tail.read():
            if rec.get("kind") == "scan":
                self.note_scan_errors(rec, "restart.jsonl")
        out = twrlib.Jsonl(rpath)
        try:
            done, summary, _ = checkmod.final_scan(self.remote, self.manifest(), out, tag="final")
        except Exception as e:
            self.harness_fail("final scan after the restart failed: %s" % e)
            return
        finally:
            out.close()
        if done.get("read_errors"):
            self.harness_fail("final scan after the restart could not read %d file(s) (ruling 40)" % done["read_errors"])
        c["complete_after_restart"] = bool(done["complete"])

    # ------------------------------------------------------------ step 11 and 12
    def manifest(self):
        try:
            return checkmod.load_manifest(self.p("manifest.jsonl")) if os.path.exists(self.man_ready) else None
        except (OSError, ValueError, AttributeError):
            return None

    def stop_mount(self, name):
        """Part A stop: fusermount3 -u, then end the process if it is still there."""
        pr = self.procs.get(name)
        rec = {}
        if twrlib.mount_present(self.mnt):
            r = twrlib.run_cmd(["fusermount3", "-u", self.mnt], timeout=60)
            rec["fusermount_u"] = {k: r[k] for k in ("exit", "stderr", "start_mono_ns", "start_real_ns", "end_mono_ns", "end_real_ns")}
        if pr is not None:
            try:
                pr.wait(timeout=10)
                rec["exit_code"] = pr.returncode
            except subprocess.TimeoutExpired:
                rec["ended"] = twrlib.stop_process(pr, signal.SIGTERM, wait_s=10)
        if twrlib.mount_present(self.mnt):
            r = twrlib.run_cmd(["fusermount3", "-uz", self.mnt], timeout=30)
            rec["fusermount_uz"] = {k: r[k] for k in ("exit", "stderr", "start_mono_ns", "end_mono_ns")}
        m, r = twrlib.clocks()
        rec["gone_mono_ns"], rec["gone_real_ns"] = m, r
        rec["mount_present_after"] = twrlib.mount_present(self.mnt)
        return rec

    def final_scan(self):
        if os.path.exists(self.p("final.jsonl")):
            return None, None, None
        out = twrlib.Jsonl(self.p("final.jsonl"))
        try:
            done, summary, files = checkmod.final_scan(self.remote, self.manifest(), out)
        except Exception as e:
            self.harness_fail("final scan failed: %s" % e)   # ruling 43
            return None, None, None
        finally:
            out.close()
        if done.get("read_errors"):
            self.harness_fail("final scan could not read %d file(s) (ruling 40)" % done["read_errors"])
        # The final scan goes to final.jsonl only. scans.jsonl holds the checker's own scans,
        # so that the scorer can compare the two (ruling 10) and so that in the flip_byte and
        # delete_file controls the last counted scan is the one before the planting (ruling 16).
        self.T["final_complete"] = done["complete"]
        return done, summary, files

    def plant(self):
        """flip_byte / delete_file controls: after the mount and the server have stopped."""
        man = self.manifest() or {}
        paths = sorted(man)
        if not paths:
            self.harness_fail("nothing to plant: empty manifest")
            return
        seed = int(self.plan["seed"])
        path = paths[seed % len(paths)]
        ap = os.path.join(self.remote, path)
        m, r = twrlib.clocks()
        if self.control == "flip_byte":
            size = os.path.getsize(ap)
            off = (seed // 7) % size if size else 0
            with open(ap, "r+b") as f:
                f.seek(off)
                b = f.read(1)
                f.seek(off)
                f.write(bytes([b[0] ^ 0xFF]))
            self.blog.write({"action": "planted_flip", "mono_ns": m, "real_ns": r, "pid": os.getpid(),
                             "command": "xor 0xff at offset %d" % off, "path": path, "offset": off,
                             "old_byte": b[0], "new_byte": b[0] ^ 0xFF})
        else:
            os.unlink(ap)
            self.blog.write({"action": "planted_delete", "mono_ns": m, "real_ns": r, "pid": os.getpid(),
                             "command": "unlink", "path": path})

    def finish(self):
        T = self.T
        self.need_mount = None                          # ruling 103: shutdown
        self.need_server = False
        # step 11
        try:
            self.check_writer() if self.procs.get("writer") else None
        except Exception:
            pass
        if self.procs.get("writer") and self.procs["writer"].poll() is None:
            self.kill_writer()
        if self.part_b and self.cut is None and self.end_state is None and self.ended_by != "cut":
            # not fired by the deadline: cut.json still says so (set in loop); errors leave it None
            pass
        self.stop_poller()
        if "poller2" in self.procs:
            self.obs.stop("poller2")
        if "proxy" in self.procs:
            self.T["proxy_stopped"] = True
            self.T["proxy_stop"] = self.stop("proxy")
        for nm in ("mount", "mount2"):
            pr = self.procs.get(nm)
            if pr is not None and (pr.poll() is None or twrlib.mount_present(self.mnt)):
                T.setdefault("mount_stop", {})[nm] = self.stop_mount(nm)
        if self.backend and self.plan.get("backend") == "stopped" and self.restored is None and self.writer_start:
            # the server comes back in every stopped trial that started writing
            self.restore_server("trial end", raise_on_fail=False)
        if not os.path.exists(self.p("final.jsonl")):
            # Part A, controls, and Part B that did not cut
            self.stop_checker()
            if "checker2" in self.procs:
                self.obs.stop("checker2")
            if self.control in ("flip_byte", "delete_file") and self.end_state is None:
                self.stop_watcher()
                if self.backend:
                    self.backend.stop_server(why="before planting")
                try:
                    self.read_scans()
                    self.plant()
                except Exception as e:
                    self.harness_fail("planting failed: %s" % e)
            else:
                # watcher stops before the final scan (step 11)
                self.stop_watcher()
            try:
                self.read_scans()
                self.final_scan()
            except Exception as e:
                self.harness_fail("final scan failed: %s" % e)
        self.stop_checker()
        if "checker2" in self.procs:
            self.obs.stop("checker2")
        self.stop_watcher()
        if self.sp is not None and self.sp.is_alive():
            self.sp.finish()
        if self.scan_read_errors:
            self.harness_fail("%d scan(s) could not read a file (ruling 40)" % self.scan_read_errors)
        if self.backend:
            try:
                self.backend.stop_server(why="trial end")
                if self.netem_set:
                    self.backend.netem_clear()
                T["link_teardown"] = self.backend.teardown_link()
            except Exception as e:
                self.err("backend teardown: %s" % e)
        self.obs.stop("heartbeat")
        self.obs.finish()
        # Ruling 75 and 85: every observer that was started must have covered the trial.
        names = list(OBSERVERS) + [n for n in ("checker2", "poller2") if n in self.procs]
        T["observers"] = self.obs.record(names)
        T["observer_notes"] = {k: v for k, v in self.obs.notes.items()}
        for name in names:
            r = T["observers"][name]
            if r["pid"] is None:
                # Ruling 88: expected only when the trial stopped in setup.
                if self.end_state != "setup_failure":
                    self.harness_fail("observer %s was never started" % name)
                continue
            if r["clean"] is not True:
                self.harness_fail("observer %s did not run cleanly: %s" % (
                    name, "; ".join(self.obs.notes[name]["why_not_clean"]) or "not stopped"))
            elif r["started_mono_ns"] is None and self.end_state != "setup_failure":
                self.harness_fail("observer %s never wrote a record" % name)
        # step 12
        if self.part_b:
            if self.cut is None:
                self.cut = self.not_fired_cut("no cut: the trial ended before a cut (%s)" % (self.end_state or self.ended_by))
            twrlib.write_json_atomic(self.p("cut.json"), self.cut)
        if self.end_state is None:
            self.end_state = "complete"
        hb = self.heartbeat_gaps()
        T["heartbeat_max_gap_ms"] = hb
        T["boot_id_end"] = twrlib.boot_id()
        if (hb["mono"] or 0) > 1000 or (hb["real"] or 0) > 1000 or T["boot_id_end"] != T.get("boot_id_start"):
            self.err("heartbeat gap or new boot: %s" % hb)
            self.end_state = "interrupted"
        T["serve_pids"] = self.backend.pids if self.backend else []
        T["mount_pids"] = self.mount_pids
        T.setdefault("mount_argv", self.mount_argv)
        T.setdefault("mount_pid", self.mount_pids[0] if self.mount_pids else None)
        T.setdefault("serve_argv", self.backend.serve_argv if self.backend else None)
        T.setdefault("netem", None)
        T.setdefault("marker_ok", False)
        T.setdefault("marker_delay_ns", None)
        T.setdefault("warmup_ok", False)
        for k in ("writer_start", "t0", "backend_restored"):
            T.setdefault(k + "_mono_ns", None)
            T.setdefault(k + "_real_ns", None)
        try:
            with open(os.path.join(self.rundir, "disk.json")) as f:
                T["disk"] = json.load(f)
        except (OSError, ValueError):
            T["disk"] = None
        T["stderr_tails"] = self.stderr_tails()
        T["ended_by"] = self.ended_by or "error"
        T["end_state"] = self.end_state
        T["errors"] = self.errors
        T["state"] = "finished"
        T.update(twrlib.stamp("end"))
        try:
            self.blog.close()
        except Exception:
            pass
        self.write_trial_json()
        logs_unsaved = False
        for name in ("mount.log", "serve.log"):
            src = os.path.join(self.logs, name)
            dst = self.p(name + ".gz")
            if os.path.exists(src):
                why = cleanmod.save_log(src, dst)
                if why:
                    logs_unsaved = True
                    self.harness_fail("could not save %s: %s" % (name, why))
            else:
                with gzip.open(dst, "wb") as fo:
                    fo.write(b"")
        # every named evidence file exists, even if empty, so the layout is complete
        for name in ("manifest.jsonl", "writer.jsonl", "polls.jsonl", "scans.jsonl", "events.jsonl",
                     "backend.jsonl", "heartbeat.jsonl", "final.jsonl") + (("serverpolls.jsonl",) if self.part_b else ()):
            if not os.path.exists(self.p(name)):
                open(self.p(name), "a").close()
        # ruling 49: the large logs are kept compressed; SHA256SUMS covers the .gz files
        mount_left = twrlib.mount_present(self.mnt)
        if mount_left:
            self.harness_fail("mount still present at the end; data folder kept")
        try:
            T["compressed"] = cleanmod.compress_evidence(self.ev)
        except OSError as e:
            self.harness_fail("compressing the logs failed: %s" % e)
        T["end_state"] = self.end_state
        T["errors"] = self.errors
        self.write_trial_json()
        self.write_sums()
        # done.jsonl has one writer, run_all.py (ruling 30)
        # delete the data files (never through a live mount)
        if logs_unsaved:
            sys.stderr.write("[%s] logs not saved; data folder kept: %s\n" % (self.tid, self.data))
        elif mount_left:
            cleanmod.clean_trial_dir(self.data)
        else:
            shutil.rmtree(self.data, ignore_errors=True)

    def stderr_tails(self):
        out = {}
        if not os.path.isdir(self.logs):
            return out
        for f in sorted(os.listdir(self.logs)):
            if f.endswith(".stderr"):
                try:
                    with open(os.path.join(self.logs, f), "rb") as fh:
                        fh.seek(0, 2)
                        size = fh.tell()
                        fh.seek(max(0, size - 2000))
                        data = fh.read().decode("utf-8", "replace")
                    if data.strip():
                        out[f] = data
                except OSError:
                    pass
        return out

    def heartbeat_gaps(self):
        gm = gr = None
        pm = pr = None
        n = 0
        try:
            with open(self.p("heartbeat.jsonl"), "rb") as f:
                for line in f:
                    try:
                        h = json.loads(line)
                    except ValueError:
                        continue
                    n += 1
                    if pm is not None:
                        gm = max(gm or 0, (h["mono_ns"] - pm) / 1e6)
                        gr = max(gr or 0, (h["real_ns"] - pr) / 1e6)
                    pm, pr = h["mono_ns"], h["real_ns"]
        except OSError:
            pass
        return {"lines": n, "mono": gm, "real": gr}

    def write_sums(self):
        lines = []
        for root, dirs, files in os.walk(self.ev):
            dirs.sort()
            for f in sorted(files):
                ap = os.path.join(root, f)
                rel = os.path.relpath(ap, self.ev)
                if rel == "SHA256SUMS":
                    continue
                lines.append("%s  %s\n" % (twrlib.sha256_file(ap), rel))
        lines.sort(key=lambda x: x[66:])
        with open(self.p("SHA256SUMS"), "w") as f:
            f.writelines(lines)
            f.flush()
            os.fsync(f.fileno())
        return twrlib.sha256_file(self.p("SHA256SUMS"))


def main():
    ap = argparse.ArgumentParser(description="Run one planned trial.")
    ap.add_argument("--design", required=True)
    ap.add_argument("--trial", required=True)
    ap.add_argument("--results", required=True)
    ap.add_argument("--data-root", default="/var/tmp/twr")
    ap.add_argument("--rclone", default="/usr/local/bin/rclone")
    a = ap.parse_args()
    if os.geteuid() != 0:
        twrlib.die("run_trial.py must run as root (network namespace, FUSE, tc)", 2)
    plan = load_design_line(a.design, a.trial)
    if plan is None:
        twrlib.die("trial %s not found in %s" % (a.trial, a.design), 2)
    ev = os.path.join(os.path.realpath(a.results), "trials", a.trial)
    if os.path.exists(ev):
        twrlib.die("evidence folder already exists, refusing to overwrite: %s" % ev, 3)

    def on_sig(signum, _frame):
        raise Aborted(signal.Signals(signum).name)

    for sg in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sg, on_sig)
    # clean anything a killed trial left behind, so this one starts clean
    stale = cleanmod.clean_stale(a.data_root, except_trial=None)
    os.makedirs(a.data_root, exist_ok=True)
    t = Trial(a, plan)
    t.stale = stale
    if stale:
        sys.stderr.write("stale cleanup: %s\n" % json.dumps(stale))
    try:
        t.run()
    except Exception as e:
        twrlib.die("could not write evidence: %s\n%s" % (e, traceback.format_exc()), 1)
    sys.stdout.write(json.dumps({"trial_id": t.tid, "end_state": t.end_state, "ended_by": t.T.get("ended_by")}) + "\n")
    sys.exit(0)


if __name__ == "__main__":
    main()
