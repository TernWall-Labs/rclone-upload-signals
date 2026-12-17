#!/usr/bin/env python3
"""One trial of the wait-loop test. Runs on the sandbox as root.

Usage: loop_trial.py --design design.jsonl --trial <id> --results <results dir>
                     --bundle <bundle dir> [--rclone /usr/local/bin/rclone]
                     [--chroot /var/tmp/twl-noble]

It reuses the first experiment's server, link, writer, watcher, checker, proxy and
heartbeat code (copied unchanged; hashes in ../evidence/copied-files.txt). It never
scores a trial. Everything it saw goes to results/trials/<id>/.

Order in a trial with a mount (plan.md, "One trial"):
 1. heartbeat, link, server, watcher, marker test, checker (scans remote/ ~10 times a second)
 2. mount (rc on 127.0.0.1:5572, the port the article's loop uses), warm-up
 3. writer prepares the manifest, backend state is set, writer writes
 4. the moment the writer reports time zero, the loop is started
 5. the loop's end is seen (poll every 2 ms); in a kill trial rclone gets SIGKILL at once
 6. check1: every file on the server's disk hashed afresh, started after the loop's end
 7. kill trials: wait until the server is quiet, then check2
 8. everything is stopped, logs saved, data deleted
"""
import argparse
import gzip
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import traceback

import twrlib
import checker
from backend import Backend

MOUNT_RC_PORT = 5572          # the article's loop asks localhost:5572
PROXY_PORT = 5574             # loop_v1-lie.sh asks localhost:5574
SETTINGS = {"log_level": "DEBUG", "slow_link": {"delay_ms": 50, "rate_mbit": 200},
            "outage_s": 30, "writer_timeout_s": 180, "scan_interval_ms": 100,
            "loop_deadline_s": 300, "quiet_s": 10, "quiet_max_s": 90,
            "after_early_wait_s": 120, "lie_forge_s": 15, "write_back_s": 5, "cache_mode": "writes"}
MiB = 1 << 20


class SetupFailure(Exception):
    pass


def ns(t):
    return {"mono_ns": t[0], "real_ns": t[1]}


class Trial:
    def __init__(self, a, plan):
        self.a = a
        self.plan = plan
        self.tid = plan["trial_id"]
        self.ev = os.path.join(a.results, "trials", self.tid)
        self.data = os.path.join("/var/tmp/twl", self.tid)
        self.remote = os.path.join(self.data, "remote")
        self.cache = os.path.join(self.data, "cache")
        self.mnt = os.path.join(self.data, "mnt")
        self.mnt2 = os.path.join(self.data, "mnt2")
        self.run_dir = os.path.join(self.data, "run")
        self.logs = os.path.join(self.data, "logs")
        self.procs = {}
        self.backend = None
        self.netem = False
        self.writer_buf = b""
        self.T = dict(plan)
        self.T.update({"state": "started", "settings": SETTINGS, "errors": [], "notes": []})
        self.rclone = a.rclone

    # ---------------------------------------------------------------- helpers
    def p(self, name):
        return os.path.join(self.ev, name)

    def save(self):
        twrlib.write_json_atomic(self.p("trial.json"), self.T)

    def spawn(self, name, argv, **kw):
        if "stdout" not in kw:
            kw["stdout"] = open(os.path.join(self.logs, name + ".stdout"), "ab")
        if "stderr" not in kw:
            kw["stderr"] = open(os.path.join(self.logs, name + ".stderr"), "ab")
        kw.setdefault("stdin", subprocess.DEVNULL)
        pr = twrlib.spawn(argv, pidfile=os.path.join(self.run_dir, name + ".pid"), **kw)
        self.procs[name] = pr
        self.T.setdefault("spawned", []).append({"name": name, "pid": pr.pid, "argv": argv,
                                                 "mono_ns": twrlib.mono()})
        return pr

    def py(self, script):
        return [sys.executable, "-B", os.path.join(self.a.bundle, script)]

    def stop(self, name, sig=signal.SIGTERM, wait_s=15):
        pr = self.procs.get(name)
        if pr is None:
            return None
        res = twrlib.stop_process(pr, sig, wait_s=wait_s)
        self.T.setdefault("stopped", {})[name] = res
        return res

    def wait_for(self, cond, timeout_s, msg):
        t_end = time.monotonic() + timeout_s
        while time.monotonic() < t_end:
            if cond():
                return
            time.sleep(0.01)
        raise SetupFailure(msg)

    # ---------------------------------------------------------------- setup
    def setup_dirs(self):
        if os.path.exists(self.data):
            raise SetupFailure("data folder already exists: %s" % self.data)
        os.makedirs(self.ev, exist_ok=False)
        for d in (self.remote, self.cache, self.mnt, self.mnt2, self.run_dir, self.logs):
            os.makedirs(d)
        self.blog = twrlib.Jsonl(self.p("backend.jsonl"))

    def start_observers(self):
        self.spawn("heartbeat", self.py("heartbeat.py") + ["--out", self.p("heartbeat.jsonl"),
                   "--disk-path", "/var/tmp"])
        self.backend = Backend(self.tid, self.rclone, self.remote, os.path.join(self.logs, "serve.log"),
                               self.blog, SETTINGS)
        self.T["link"] = dict(self.backend.n)
        try:
            self.backend.setup_link()
        except Exception as e:
            raise SetupFailure("link: %s" % e)
        finally:
            self.T["link_commands"] = self.backend.link_cmds
        try:
            self.backend.start_server(os.path.join(self.run_dir, "serve.pid"))
        except Exception as e:
            raise SetupFailure("server: %s" % e)
        self.T["serve_argv"] = self.backend.serve_argv
        wready = os.path.join(self.run_dir, "watcher.ready")
        self.ack_req = os.path.join(self.run_dir, "ack.req")
        self.ack_file = os.path.join(self.run_dir, "ack.json")
        self.spawn("watcher", self.py("watcher.py") + ["--remote", self.remote, "--out", self.p("events.jsonl"),
                   "--ready-file", wready, "--ack-req", self.ack_req, "--ack-file", self.ack_file])
        self.wait_for(lambda: os.path.exists(wready), 10, "watcher did not start")
        self.marker_test()
        self.man_ready = os.path.join(self.run_dir, "manifest.ready")
        self.spawn("checker", self.py("checker.py") + ["--remote", self.remote, "--trial", self.tid,
                   "--out", self.p("scans.jsonl"), "--manifest", self.p("manifest.jsonl"),
                   "--ready-file", self.man_ready, "--interval-ms", str(SETTINGS["scan_interval_ms"])])

    def marker_test(self):
        """As in the first experiment: write and delete a marker in remote/, the watcher must log both."""
        name = ".twr-marker-%s" % self.tid
        path = os.path.join(self.remote, name)
        tail = twrlib.Tail(self.p("events.jsonl"))
        m0, r0 = twrlib.clocks()
        with open(path, "wb") as f:
            f.write(b"marker\n")
        time.sleep(0.2)
        m1, r1 = twrlib.clocks()
        os.unlink(path)
        seen = {"create": None, "delete": None}
        t_end = time.monotonic() + 5
        while time.monotonic() < t_end and not (seen["create"] and seen["delete"]):
            for ev in tail.read():
                if ev.get("name") == name and ev.get("dir") == "":
                    if "IN_CREATE" in ev["mask"] and seen["create"] is None:
                        seen["create"] = ev["read_mono_ns"]
                    if "IN_DELETE" in ev["mask"] and seen["delete"] is None:
                        seen["delete"] = ev["read_mono_ns"]
            time.sleep(0.01)
        ok = bool(seen["create"] and seen["delete"])
        self.T["marker"] = {"name": name, "create_mono_ns": m0, "delete_mono_ns": m1,
                            "event_create_read_mono_ns": seen["create"], "event_delete_read_mono_ns": seen["delete"]}
        self.T["marker_ok"] = ok
        self.T["marker_delay_ns"] = (seen["create"] - m0) if seen["create"] else None
        if not ok:
            raise SetupFailure("watcher did not log the marker file")

    def mount_argv(self):
        url = "http://%s:8080" % self.backend.n["ns_ip"]
        argv = [self.rclone, "mount", ":webdav,url='%s',vendor=rclone:" % url, self.mnt,
                "--vfs-cache-mode", SETTINGS["cache_mode"]]
        if self.plan.get("behaviour") == "rc_defaults":
            # only --rc, every rc setting at rclone's default (the article says "started with --rc")
            argv += ["--cache-dir", self.cache, "--rc"]
        else:
            argv += ["--vfs-write-back", "%ds" % SETTINGS["write_back_s"], "--cache-dir", self.cache,
                     "--rc", "--rc-addr", "127.0.0.1:%d" % MOUNT_RC_PORT, "--rc-no-auth"]
        argv += ["--log-file", os.path.join(self.logs, "mount.log"), "--log-level", SETTINGS["log_level"]]
        return argv

    def start_two_mounts(self):
        """One rclone process (rcd) serving two mounts, twa: on mnt and twb: on mnt2."""
        url = "http://%s:8080/" % self.backend.n["ns_ip"]
        env = dict(os.environ)
        for r in ("TWA", "TWB"):
            env["RCLONE_CONFIG_%s_TYPE" % r] = "webdav"
            env["RCLONE_CONFIG_%s_URL" % r] = url
            env["RCLONE_CONFIG_%s_VENDOR" % r] = "rclone"
        argv = [self.rclone, "rcd", "--rc-addr", "127.0.0.1:%d" % MOUNT_RC_PORT, "--rc-no-auth",
                "--cache-dir", self.cache, "--log-file", os.path.join(self.logs, "mount.log"),
                "--log-level", SETTINGS["log_level"]]
        self.T["mount_argv"] = argv
        self.T["mount_env_remotes"] = {k: v for k, v in env.items() if k.startswith("RCLONE_CONFIG_TW")}
        m, r = twrlib.clocks()
        pr = self.spawn("mount", argv, env=env)
        self.T["mount_pid"] = pr.pid
        self.wait_for(lambda: twrlib.tcp_probe("127.0.0.1", MOUNT_RC_PORT, 0.3) == "open", 30, "rcd did not start")
        rc = twrlib.RcClient("127.0.0.1", MOUNT_RC_PORT, 30.0)
        calls = []
        try:
            for fs, mp in (("twa:", self.mnt), ("twb:", self.mnt2)):
                params = {"fs": fs, "mountPoint": mp, "vfsOpt": {"CacheMode": "writes"}}
                res = rc.call("mount/mount", params)
                calls.append({"call": "mount/mount", "params": params, "ok": res["ok"], "body": res.get("body"),
                              "error": res.get("error")})
                if not res["ok"]:
                    raise SetupFailure("mount/mount %s failed: %s %s" % (fs, res.get("error"), res.get("body")))
            self.wait_for(lambda: twrlib.mount_present(self.mnt) and twrlib.mount_present(self.mnt2), 30,
                          "two mounts not present")
            for call, params in (("vfs/list", {}), ("vfs/stats", {}), ("vfs/stats", {"fs": "twa:"})):
                res = rc.call(call, params)
                calls.append({"call": call, "params": params, "ok": res["ok"], "http_status": res.get("http_status"),
                              "body": res.get("body"), "error": res.get("error")})
        finally:
            rc.close()
            self.T["two_mount_calls"] = calls
        m2, r2 = twrlib.clocks()
        self.T["mount_ready"] = {"start_mono_ns": m, "start_real_ns": r, "ready_mono_ns": m2, "ready_real_ns": r2}
        return pr

    def start_mount(self):
        for port in (MOUNT_RC_PORT, PROXY_PORT):
            if twrlib.tcp_probe("127.0.0.1", port, 0.3) != "refused":
                raise SetupFailure("port %d is not free before the mount" % port)
        if self.plan.get("behaviour") == "two_mounts":
            return self.start_two_mounts()
        argv = self.mount_argv()
        self.T["mount_argv"] = argv
        m, r = twrlib.clocks()
        pr = self.spawn("mount", argv)
        self.T["mount_pid"] = pr.pid
        defaults = self.plan.get("behaviour") == "rc_defaults"
        t_end = time.monotonic() + 30
        while time.monotonic() < t_end:
            if pr.poll() is not None:
                raise SetupFailure("mount exited at start, code %s" % pr.returncode)
            if twrlib.mount_present(self.mnt) and (defaults or
                                                   twrlib.tcp_probe("127.0.0.1", MOUNT_RC_PORT, 0.3) == "open"):
                if defaults:
                    time.sleep(1.0)
                    self.T["rc_probe"] = {"127.0.0.1": twrlib.tcp_probe("127.0.0.1", MOUNT_RC_PORT, 0.3),
                                          "ss": twrlib.run_cmd(["ss", "-ltnp"])["stdout"]}
                m2, r2 = twrlib.clocks()
                self.T["mount_ready"] = {"start_mono_ns": m, "start_real_ns": r, "ready_mono_ns": m2, "ready_real_ns": r2}
                return pr
            time.sleep(0.02)
        raise SetupFailure("mount not ready in 30 s")

    def watcher_sync(self, timeout_s=2.0):
        wp = self.procs.get("watcher")
        self.ack_n = getattr(self, "ack_n", 0) + 1
        with open(self.ack_req + ".tmp", "w") as f:
            f.write("%d\n" % self.ack_n)
        os.replace(self.ack_req + ".tmp", self.ack_req)
        t_end = time.monotonic() + timeout_s
        next_sig = 0.0
        while time.monotonic() < t_end:
            if time.monotonic() >= next_sig:
                os.kill(wp.pid, signal.SIGUSR1)
                next_sig = time.monotonic() + 0.5
            try:
                with open(self.ack_file) as f:
                    ack = json.load(f)
            except (OSError, ValueError):
                ack = None
            if isinstance(ack, dict) and isinstance(ack.get("seq"), int) and ack["seq"] >= self.ack_n:
                return ack
            time.sleep(0.005)
        return None

    def warmup(self, list_only):
        w = {"start": ns(twrlib.clocks())}
        try:
            if list_only:
                w["listing"] = sorted(os.listdir(self.mnt))
                w["action"] = "listdir mount root"
            else:
                os.mkdir(os.path.join(self.mnt, self.tid))
                w["listing"] = sorted(os.listdir(os.path.join(self.mnt, self.tid)))
                w["action"] = "mkdir and listdir trial folder"
        except OSError as e:
            raise SetupFailure("warm-up failed: %s" % e)
        w["end"] = ns(twrlib.clocks())
        self.T["warmup"] = w
        if not list_only:
            t_end = time.monotonic() + 15
            while time.monotonic() < t_end:
                ack = self.watcher_sync()
                if ack and self.tid in (ack.get("dirs") or []):
                    self.T["trial_dir_watched_mono_ns"] = ack.get("ack_mono_ns")
                    return
                time.sleep(0.05)
            raise SetupFailure("watcher has no watch on the trial folder")

    def start_writer(self, notify):
        beh = self.plan.get("behaviour")
        if beh == "keeps_writing":
            argv = self.py("keep_writing.py") + ["--mnt", self.mnt, "--trial", self.tid, "--mode", self.plan["write_mode"],
                                                 "--seed", str(self.plan["seed"]), "--manifest", self.p("manifest.jsonl"),
                                                 "--log", self.p("writer.jsonl")]
        else:
            workload = "none" if self.plan.get("control") == "no_writes" else self.plan["workload"]
            argv = self.py("writer.py") + ["--mnt", self.mnt, "--trial", self.tid, "--workload", workload,
                                           "--seed", str(self.plan["seed"]), "--manifest", self.p("manifest.jsonl"),
                                           "--log", self.p("writer.jsonl"), "--t0-file", os.path.join(self.run_dir, "t0"),
                                           "--notify-pids", ",".join(str(x) for x in notify)]
        self.T["writer_argv"] = argv
        pr = self.spawn("writer", argv, stdout=subprocess.PIPE, stdin=subprocess.PIPE)
        os.set_blocking(pr.stdout.fileno(), False)
        t_end = time.monotonic() + 120
        while time.monotonic() < t_end:
            for line in self.writer_lines():
                if line.startswith("READY"):
                    self.T["manifest_files"] = int(line.split()[1])
                    m, r = twrlib.clocks()
                    with open(self.man_ready, "w") as f:
                        f.write("%d %d\n" % (m, r))
                    self.T["writer_ready"] = {"mono_ns": m, "real_ns": r}
                    return pr
            if pr.poll() is not None:
                raise SetupFailure("writer exited while preparing, code %s" % pr.returncode)
            time.sleep(0.01)
        raise SetupFailure("writer did not prepare in 120 s")

    def writer_lines(self):
        pr = self.procs.get("writer")
        if pr is None or pr.stdout is None:
            return []
        try:
            data = os.read(pr.stdout.fileno(), 65536)
        except (BlockingIOError, OSError):
            data = b""
        self.writer_buf += data
        out = []
        while b"\n" in self.writer_buf:
            line, self.writer_buf = self.writer_buf.split(b"\n", 1)
            line = line.decode("utf-8", "replace")
            self.T.setdefault("writer_stdout", []).append(line[:500])
            out.append(line)
        return out

    def set_backend(self):
        b = self.plan["backend"]
        if b == "stopped":
            self.backend.stop_server(why="backend state stopped")
            try:
                self.backend.confirm_refused()
            except RuntimeError as e:
                raise SetupFailure(str(e))
        elif b == "slow":
            sl = SETTINGS["slow_link"]
            try:
                self.backend.netem_set(sl["delay_ms"], sl["rate_mbit"])
            except RuntimeError as e:
                raise SetupFailure(str(e))
            self.netem = True
            self.T["netem"] = self.backend.netem_cmds
        elif b != "healthy":
            raise SetupFailure("unknown backend %r" % b)

    def restore(self, why):
        if self.T.get("restored"):
            return
        try:
            self.backend.start_server(os.path.join(self.run_dir, "serve.pid"))
            m, r = twrlib.clocks()
            self.T["restored"] = {"mono_ns": m, "real_ns": r, "why": why}
        except Exception as e:
            self.T["errors"].append("server restore failed (%s): %s" % (why, e))
            self.T["restored"] = {"failed": str(e), "why": why}

    # ---------------------------------------------------------------- the loop
    def loop_argv(self):
        name = "loop_%s.sh" % self.plan["loop"]
        if self.plan.get("bash") == "minimal":
            dst = os.path.join(self.a.chroot, "twl")
            os.makedirs(dst, exist_ok=True)
            shutil.copyfile(os.path.join(self.a.bundle, "loop", name), os.path.join(dst, name))
            # the loop runs as uid 1000, not root: bash ignores PS4 from the environment for root
            argv = ["chroot", "--userspec=1000:1000", self.a.chroot, "/usr/bin/env", "-i", "PATH=/usr/bin:/bin",
                    "HOME=/tmp", "PS4=+${EPOCHREALTIME} ", "/bin/bash", "-x", "/twl/" + name]
            env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}
        else:
            argv = ["setpriv", "--reuid=1000", "--regid=1000", "--clear-groups",
                    "/bin/bash", "-x", os.path.join(self.a.bundle, "loop", name)]
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/user", "PS4": "+${EPOCHREALTIME} "}
        return argv, env

    def start_loop(self):
        argv, env = self.loop_argv()
        self.T["loop_argv"] = argv
        self.T["loop_env"] = env
        self.T["loop_file_sha256"] = twrlib.sha256_file(os.path.join(self.a.bundle, "loop", "loop_%s.sh" % self.plan["loop"]))
        m, r = twrlib.clocks()
        pr = self.spawn("loop", argv, stdout=open(self.p("loop.stdout"), "ab"), stderr=open(self.p("loop.trace"), "ab"),
                        env=env)
        self.T["loop_start"] = {"mono_ns": m, "real_ns": r, "pid": pr.pid}
        return pr

    def kill_loop(self, why):
        pr = self.procs.get("loop")
        if pr is None or pr.poll() is not None:
            return
        m, r = twrlib.clocks()
        try:
            os.killpg(pr.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        pr.wait(timeout=10)
        self.T["loop_killed"] = {"mono_ns": m, "real_ns": r, "why": why}

    def check(self, name):
        out = twrlib.Jsonl(self.p(name + ".jsonl"))
        man = checker.load_manifest(self.p("manifest.jsonl"))
        done, summary, files = checker.final_scan(self.remote, man, out)
        out.close()
        rec = {"start_mono_ns": summary["start_mono_ns"], "start_real_ns": summary["start_real_ns"],
               "end_mono_ns": summary["end_mono_ns"], "end_real_ns": summary["end_real_ns"],
               "verdict": done["verdict"], "complete": done["complete"], "expected": done["expected"],
               "present": done["present"], "hash_ok": done["hash_ok"], "files": done["files"],
               "bad_total": done["bad_total"], "bad": done["bad"], "read_errors": done["read_errors"],
               "why_counts": done["why_counts"]}
        self.T[name] = rec
        return rec

    def kill_mount(self):
        pr = self.procs.get("mount")
        m, r = twrlib.clocks()
        try:
            os.kill(pr.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        m2, r2 = twrlib.clocks()
        self.T["mount_kill"] = {"mono_ns": m, "real_ns": r, "sent_mono_ns": m2}
        try:
            pr.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        self.T["mount_kill"]["gone_mono_ns"] = twrlib.mono()
        res = twrlib.run_cmd(["fusermount3", "-uz", self.mnt], timeout=30)
        self.T["mount_kill"]["fusermount_uz"] = {k: res[k] for k in ("exit", "stderr")}

    def wait_server_quiet(self):
        """Until the server lists no active transfer and remote/ had no event for quiet_s."""
        tail = twrlib.Tail(self.p("events.jsonl"))
        rc = twrlib.RcClient(self.backend.n["ns_ip"], 5573, 1.0)
        last_event = twrlib.mono()
        t_end = time.monotonic() + SETTINGS["quiet_max_s"]
        res = {"quiet": False}
        try:
            while time.monotonic() < t_end:
                if tail.read():
                    last_event = twrlib.mono()
                r = rc.call("core/stats")
                busy = (not r["ok"]) or bool((r.get("body") or {}).get("transferring"))
                if not busy and twrlib.mono() - last_event >= SETTINGS["quiet_s"] * 1e9:
                    res = {"quiet": True, "mono_ns": twrlib.mono()}
                    break
                time.sleep(0.2)
        finally:
            rc.close()
        self.T["server_quiet"] = res

    def wait_complete(self, limit_s):
        """After an early result: wait for the continuous checker to see the remote complete."""
        tail = twrlib.Tail(self.p("scans.jsonl"))
        t_end = time.monotonic() + limit_s
        while time.monotonic() < t_end:
            for s in tail.read():
                if s.get("complete"):
                    self.T["complete_later"] = {"scan_end_mono_ns": s["end_mono_ns"], "seq": s.get("seq")}
                    return
            if self.plan["backend"] == "stopped" and not self.T.get("restored") and \
                    twrlib.mono() >= self.t0[0] + SETTINGS["outage_s"] * 1e9 and not self.plan.get("never_restore"):
                self.restore("outage over")
            time.sleep(0.1)
        self.T["complete_later"] = None

    # ---------------------------------------------------------------- main flow
    def run(self):
        beh = self.plan.get("behaviour")
        if beh == "no_rclone":
            return self.run_no_rclone()
        self.start_observers()
        self.start_mount()
        notify = []
        if self.plan.get("control") == "lie":
            self.spawn("proxy", self.py("proxy.py") + ["--listen-port", str(PROXY_PORT), "--upstream-port",
                       str(MOUNT_RC_PORT), "--t0-file", os.path.join(self.run_dir, "t0"),
                       "--forge-s", str(SETTINGS["lie_forge_s"]), "--out", self.p("proxy.jsonl")])
            self.wait_for(lambda: twrlib.tcp_probe("127.0.0.1", PROXY_PORT, 0.2) == "open", 10, "proxy did not start")
            notify.append(self.procs["proxy"].pid)
        if beh is not None:
            # behaviour trials only: a second, slow observer of what rclone reports (1 cycle a second)
            self.spawn("poller", self.py("poller.py") + ["--port", str(MOUNT_RC_PORT), "--out", self.p("polls.jsonl"),
                       "--interval-ms", "1000", "--timeout-ms", "500"])
        self.warmup(list_only=self.plan.get("control") == "no_writes")
        writer = self.start_writer(notify)
        self.set_backend()
        self.save()
        ws = twrlib.clocks()
        self.T["writer_start"] = ns(ws)
        writer.stdin.write(b"GO\n")
        writer.stdin.flush()
        # wait for time zero; start the loop that moment
        self.t0 = None
        loop = None
        while self.t0 is None:
            for line in self.writer_lines():
                if line.startswith("T0 "):
                    loop = self.start_loop()
                    _, m, r = line.split()
                    self.t0 = (int(m), int(r))
                    self.T["t0"] = {"mono_ns": self.t0[0], "real_ns": self.t0[1]}
                    break
                if line.startswith("FAILED") or line.startswith("HARNESS"):
                    self.T["end_state"] = "writer_error"
                    self.T["errors"].append("writer: " + line[:500])
                    return
            if self.t0 is not None:
                break
            now = twrlib.mono()
            if self.plan["backend"] == "stopped" and not self.T.get("restored") and \
                    now >= ws[0] + SETTINGS["writer_timeout_s"] * 1e9 and not self.plan.get("never_restore"):
                self.restore("writer timeout")
                self.T["writer_timeout"] = True
            if now >= ws[0] + (SETTINGS["writer_timeout_s"] + 60) * 1e9:
                self.T["end_state"] = "writer_timeout"
                return
            if writer.poll() is not None:
                time.sleep(0.05)
                rest = self.writer_lines()
                if not any(l.startswith(("T0 ", "FAILED", "HARNESS")) for l in rest):
                    self.T["end_state"] = "writer_error"
                    self.T["errors"].append("writer exited %s without time zero" % writer.returncode)
                    return
                self.writer_buf = ("\n".join(rest) + "\n").encode() + self.writer_buf
                self.T["writer_stdout"] = self.T["writer_stdout"][:-len(rest)]
                continue
            time.sleep(0.002)
        self.T["loop_start_after_t0_ns"] = self.T["loop_start"]["mono_ns"] - self.t0[0]
        deadline = self.t0[0] + int(self.plan.get("loop_deadline_s", SETTINGS["loop_deadline_s"]) * 1e9)
        kill_at = self.plan.get("kill_rclone_at_s")
        kill_at_ns = self.t0[0] + int(kill_at * 1e9) if kill_at is not None else None
        while loop.poll() is None:
            now = twrlib.mono()
            if self.plan["backend"] == "stopped" and not self.T.get("restored") and not self.plan.get("never_restore") \
                    and now >= self.t0[0] + SETTINGS["outage_s"] * 1e9:
                self.restore("outage over")
                continue
            if kill_at_ns is not None and now >= kill_at_ns and "mount_kill" not in self.T:
                self.kill_mount()
                continue
            if now >= deadline:
                self.kill_loop("deadline %ss after time zero" % self.plan.get("loop_deadline_s", SETTINGS["loop_deadline_s"]))
                break
            self.writer_lines()
            time.sleep(0.002)
        m, r = twrlib.clocks()
        ended_by_itself = "loop_killed" not in self.T
        self.T["loop_end"] = {"mono_ns": m, "real_ns": r, "exit": loop.returncode, "ended_by_itself": ended_by_itself}
        if ended_by_itself and self.plan.get("kill"):
            self.kill_mount()                      # the stop test: SIGKILL right after the loop ends
        if ended_by_itself or self.plan.get("behaviour"):
            c1 = self.check("check1")
            c1["started_after_loop_end"] = c1["start_mono_ns"] > m
            self.T["check1"] = c1
        if self.plan.get("kill") and ended_by_itself:
            self.wait_server_quiet()
            self.check("check2")
        elif ended_by_itself and not self.T["check1"]["complete"]:
            self.wait_complete(SETTINGS["after_early_wait_s"])
        if self.plan.get("behaviour") == "keeps_writing":
            # let the program finish, then see whether the remote ends complete
            t_end = time.monotonic() + 120
            while writer.poll() is None and time.monotonic() < t_end:
                self.writer_lines()
                time.sleep(0.05)
            self.writer_lines()
            if not self.T["check1"]["complete"]:
                self.wait_complete(60)
        self.T["end_state"] = "finished"

    def run_no_rclone(self):
        """The loop with nothing on port 5572."""
        if twrlib.tcp_probe("127.0.0.1", MOUNT_RC_PORT, 0.3) != "refused":
            raise SetupFailure("port 5572 is in use")
        self.t0 = twrlib.clocks()
        self.T["t0"] = ns(self.t0)
        loop = self.start_loop()
        deadline = self.t0[0] + int(self.plan["loop_deadline_s"] * 1e9)
        while loop.poll() is None and twrlib.mono() < deadline:
            time.sleep(0.005)
        if loop.poll() is None:
            self.kill_loop("deadline %ss" % self.plan["loop_deadline_s"])
        m, r = twrlib.clocks()
        self.T["loop_end"] = {"mono_ns": m, "real_ns": r, "exit": loop.returncode,
                              "ended_by_itself": "loop_killed" not in self.T}
        self.T["end_state"] = "finished"

    # ---------------------------------------------------------------- teardown
    def teardown(self):
        self.kill_loop("teardown")
        for name in ("poller", "proxy"):
            self.stop(name)
        pr = self.procs.get("mount")
        if pr is not None and pr.poll() is None:
            res = twrlib.run_cmd(["fusermount3", "-u", self.mnt], timeout=60)
            self.T["unmount"] = {k: res[k] for k in ("exit", "stderr", "start_mono_ns", "end_mono_ns")}
            if twrlib.mount_present(self.mnt2):
                res = twrlib.run_cmd(["fusermount3", "-u", self.mnt2], timeout=60)
                self.T["unmount2"] = {k: res[k] for k in ("exit", "stderr")}
            self.stop("mount", wait_s=60)
        for mp, key in ((self.mnt, "unmount_lazy"), (self.mnt2, "unmount2_lazy")):
            if twrlib.mount_present(mp):
                res = twrlib.run_cmd(["fusermount3", "-uz", mp], timeout=30)
                self.T[key] = {k: res[k] for k in ("exit", "stderr")}
        w = self.procs.get("writer")
        if w is not None and w.poll() is None:
            self.stop("writer", signal.SIGKILL, wait_s=10)
        self.stop("checker", wait_s=30)
        self.stop("watcher", wait_s=30)
        if self.backend is not None:
            if self.netem:
                try:
                    self.backend.netem_clear()
                except Exception as e:
                    self.T["errors"].append("netem clear: %s" % e)
            try:
                self.backend.stop_server(why="trial end")
            except Exception as e:
                self.T["errors"].append("server stop: %s" % e)
            self.T["link_teardown"] = self.backend.teardown_link()
            self.T["serve_pids"] = self.backend.pids
        self.stop("heartbeat")
        for name in ("mount.log", "serve.log"):
            src = os.path.join(self.logs, name)
            if os.path.exists(src):
                with open(src, "rb") as f, gzip.open(self.p(name + ".gz"), "wb") as g:
                    shutil.copyfileobj(f, g)
        for fn in sorted(os.listdir(self.logs)):
            if fn.endswith(".stderr") or fn.endswith(".stdout"):
                src = os.path.join(self.logs, fn)
                if os.path.getsize(src):
                    shutil.copyfile(src, self.p("proc-" + fn))
        if twrlib.mount_present(self.mnt) or twrlib.mount_present(self.mnt2):
            self.T["errors"].append("mount still present; data folder kept")
        else:
            shutil.rmtree(self.data, ignore_errors=True)

    def write_sums(self):
        lines = []
        for fn in sorted(os.listdir(self.ev)):
            if fn == "SHA256SUMS":
                continue
            lines.append("%s  %s\n" % (twrlib.sha256_file(self.p(fn)), fn))
        with open(self.p("SHA256SUMS"), "w") as f:
            f.writelines(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--design", required=True)
    ap.add_argument("--trial", required=True)
    ap.add_argument("--results", required=True)
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--rclone", default="/usr/local/bin/rclone")
    ap.add_argument("--chroot", default="/var/tmp/twl-noble")
    a = ap.parse_args()
    plan = None
    for rec in twrlib.read_jsonl(a.design):
        if rec["trial_id"] == a.trial:
            plan = rec
    if plan is None:
        twrlib.die("trial %s not in design" % a.trial)
    t = Trial(a, plan)
    t.setup_dirs()
    t.T["start"] = ns(twrlib.clocks())
    t.T["boot_id"] = twrlib.boot_id()
    t.save()
    code = 0
    try:
        t.run()
    except SetupFailure as e:
        t.T["end_state"] = "setup_failure"
        t.T["errors"].append(str(e))
        code = 0
    except Exception as e:  # noqa: BLE001 - recorded
        t.T["end_state"] = "harness_error"
        t.T["errors"].append("%s: %s" % (type(e).__name__, e))
        t.T["traceback"] = traceback.format_exc()
        code = 2
    finally:
        try:
            t.teardown()
        except Exception as e:  # noqa: BLE001
            t.T["errors"].append("teardown: %s: %s" % (type(e).__name__, e))
            t.T["teardown_traceback"] = traceback.format_exc()
            code = 2
        t.T["end"] = ns(twrlib.clocks())
        t.T["state"] = "done"
        t.save()
        t.write_sums()
    sys.exit(code)


if __name__ == "__main__":
    main()
