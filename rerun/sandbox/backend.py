"""Server and link control for one trial.

The WebDAV server runs in the trial's own network namespace. A veth pair
joins it to the root namespace, where the mount runs. `tc netem` is put
only on the two ends of that veth pair. Nothing here touches ens3,
enp7s0, wg0 or the firewall, and no address is public (10.213.x.x/30).
"""
import hashlib
import http.client
import os
import signal
import subprocess
import time

import twrlib

SERVE_PORT = 8080
SERVE_RC_PORT = 5573
FORBIDDEN_IFACES = {"ens3", "enp7s0", "wg0"}


def link_names(trial):
    h = hashlib.sha1(trial.encode()).hexdigest()
    sub = int(h[8:12], 16) % 250 + 1
    return {
        "netns": "twrns-" + h[:10],
        "veth_host": "twh" + h[:8],
        "veth_ns": "twn" + h[:8],
        "host_ip": "10.213.%d.1" % sub,
        "ns_ip": "10.213.%d.2" % sub,
        "prefix": 30,
    }


class Backend:
    def __init__(self, trial, rclone, remote, log_path, backend_log, settings, state_cb=None):
        self.trial = trial
        self.rclone = rclone
        self.remote = remote
        self.log_path = log_path
        self.blog = backend_log          # twrlib.Jsonl for backend.jsonl
        self.settings = settings
        self.n = link_names(trial)
        self.proc = None
        self.pids = []
        self.serve_argv = None
        self.netem_cmds = None
        self.link_cmds = []
        self.state_cb = state_cb
        self.pidfile = None

    # ------------------------------------------------------------ link
    def _run(self, argv, record=True):
        for a in argv:
            if a in FORBIDDEN_IFACES:
                raise RuntimeError("refusing a command on interface %s" % a)
        res = twrlib.run_cmd(argv)
        if record:
            self.link_cmds.append({k: res[k] for k in ("argv", "exit", "stderr", "start_mono_ns", "start_real_ns")})
        return res

    def setup_link(self):
        n = self.n
        steps = [
            ["ip", "netns", "add", n["netns"]],
            ["ip", "link", "add", n["veth_host"], "type", "veth", "peer", "name", n["veth_ns"]],
            ["ip", "link", "set", n["veth_ns"], "netns", n["netns"]],
            ["ip", "addr", "add", "%s/%d" % (n["host_ip"], n["prefix"]), "dev", n["veth_host"]],
            ["ip", "link", "set", n["veth_host"], "up"],
            ["ip", "-n", n["netns"], "addr", "add", "%s/%d" % (n["ns_ip"], n["prefix"]), "dev", n["veth_ns"]],
            ["ip", "-n", n["netns"], "link", "set", n["veth_ns"], "up"],
            ["ip", "-n", n["netns"], "link", "set", "lo", "up"],
        ]
        for argv in steps:
            r = self._run(argv)
            if r["exit"] != 0:
                raise RuntimeError("link setup failed: %s: %s" % (" ".join(argv), r["stderr"].strip()))
        # wait until the address answers (no DAD on IPv4, but be safe)
        t_end = time.monotonic() + 5
        while time.monotonic() < t_end:
            if twrlib.tcp_probe(n["ns_ip"], SERVE_PORT, 0.5) == "refused":
                return
            time.sleep(0.05)

    def teardown_link(self):
        n = self.n
        out = []
        if os.path.exists("/run/netns/" + n["netns"]):
            out.append(twrlib.run_cmd(["ip", "netns", "del", n["netns"]]))
        if os.path.exists("/sys/class/net/" + n["veth_host"]):
            out.append(twrlib.run_cmd(["ip", "link", "del", n["veth_host"]]))
        return [{k: r[k] for k in ("argv", "exit", "stderr")} for r in out]

    # ------------------------------------------------------------ netem
    def netem_set(self, delay_ms, rate_mbit, limit=None):
        n = self.n
        q = ["netem", "delay", "%dms" % delay_ms, "rate", "%dmbit" % rate_mbit]
        if limit:
            q += ["limit", str(limit)]
        cmds = [["tc", "qdisc", "add", "dev", n["veth_host"], "root"] + q,
                ["ip", "netns", "exec", n["netns"], "tc", "qdisc", "add", "dev", n["veth_ns"], "root"] + q]
        m, r = twrlib.clocks()
        results = []
        for c in cmds:
            res = twrlib.run_cmd(c)
            results.append({"argv": c, "exit": res["exit"], "stderr": res["stderr"]})
            if res["exit"] != 0:
                raise RuntimeError("netem failed: %s: %s" % (" ".join(c), res["stderr"]))
        show = [twrlib.run_cmd(["tc", "qdisc", "show", "dev", n["veth_host"]])["stdout"].strip(),
                twrlib.run_cmd(["ip", "netns", "exec", n["netns"], "tc", "qdisc", "show", "dev", n["veth_ns"]])["stdout"].strip()]
        self.netem_cmds = [" ".join(c) for c in cmds]
        self.blog.write({"action": "netem_set", "mono_ns": m, "real_ns": r, "pid": None,
                         "command": self.netem_cmds, "results": results, "qdisc_show": show})

    def netem_clear(self):
        if not self.netem_cmds:
            return
        n = self.n
        stats = [twrlib.run_cmd(["tc", "-s", "qdisc", "show", "dev", n["veth_host"]])["stdout"].strip(),
                 twrlib.run_cmd(["ip", "netns", "exec", n["netns"], "tc", "-s", "qdisc", "show", "dev", n["veth_ns"]])["stdout"].strip()]
        cmds = [["tc", "qdisc", "del", "dev", n["veth_host"], "root"],
                ["ip", "netns", "exec", n["netns"], "tc", "qdisc", "del", "dev", n["veth_ns"], "root"]]
        m, r = twrlib.clocks()
        results = [dict(argv=c, **{k: v for k, v in twrlib.run_cmd(c).items() if k in ("exit", "stderr")}) for c in cmds]
        self.blog.write({"action": "netem_clear", "mono_ns": m, "real_ns": r, "pid": None,
                         "command": [" ".join(c) for c in cmds], "results": results, "qdisc_stats_before": stats})
        self.netem_cmds_cleared = True

    # ------------------------------------------------------------ server
    def start_server(self, pidfile, ready_timeout_s=20):
        n = self.n
        argv = ["ip", "netns", "exec", n["netns"], self.rclone, "serve", "webdav", self.remote,
                "--addr", "%s:%d" % (n["ns_ip"], SERVE_PORT),
                "--rc", "--rc-addr", "%s:%d" % (n["ns_ip"], SERVE_RC_PORT), "--rc-no-auth",
                "--log-file", self.log_path, "--log-level", self.settings["log_level"]]
        self.serve_argv = argv
        m, r = twrlib.clocks()
        logf = open(self.log_path, "ab")
        try:
            self.proc = twrlib.spawn(argv, stdout=logf, stderr=logf, stdin=subprocess.DEVNULL, pidfile=pidfile)
        finally:
            logf.close()
        self.pidfile = pidfile
        self.pids.append(self.proc.pid)
        if self.state_cb:
            self.state_cb()
        self.blog.write({"action": "serve_start", "mono_ns": m, "real_ns": r, "pid": self.proc.pid,
                         "command": argv})
        # ready: WebDAV answers PROPFIND / and the rc port accepts
        t_end = time.monotonic() + ready_timeout_s
        last = None
        while time.monotonic() < t_end:
            if self.proc.poll() is not None:
                raise RuntimeError("server exited at start, code %s" % self.proc.returncode)
            try:
                c = http.client.HTTPConnection(n["ns_ip"], SERVE_PORT, timeout=1)
                c.request("PROPFIND", "/", headers={"Depth": "0"})
                st = c.getresponse().status
                c.close()
                if st == 207 and twrlib.tcp_probe(n["ns_ip"], SERVE_RC_PORT, 0.5) == "open":
                    m2, r2 = twrlib.clocks()
                    self.blog.write({"action": "serve_ready", "mono_ns": m2, "real_ns": r2,
                                     "pid": self.proc.pid, "command": "PROPFIND / -> %d" % st})
                    return m2
                last = "status %s" % st
            except Exception as e:
                last = str(e)
            time.sleep(0.02)
        raise RuntimeError("server not ready in %ss: %s" % (ready_timeout_s, last))

    def stop_server(self, sig=signal.SIGTERM, why=""):
        if self.proc is None or self.proc.poll() is not None:
            return None
        m, r = twrlib.clocks()
        pid = self.proc.pid
        res = twrlib.stop_process(self.proc, sig, wait_s=10)
        m2, r2 = twrlib.clocks()
        self.blog.write({"action": "serve_stop", "mono_ns": m, "real_ns": r, "pid": pid,
                         "command": "kill -%s %d" % (signal.Signals(sig).name, pid), "why": why,
                         "exited_mono_ns": m2, "exited_real_ns": r2, "result": res})
        return m

    def confirm_refused(self, timeout_s=5):
        n = self.n
        t_end = time.monotonic() + timeout_s
        last = None
        while time.monotonic() < t_end:
            last = twrlib.tcp_probe(n["ns_ip"], SERVE_PORT, 1.0)
            if last == "refused":
                m, r = twrlib.clocks()
                self.blog.write({"action": "refused_confirmed", "mono_ns": m, "real_ns": r, "pid": None,
                                 "command": "connect %s:%d -> ECONNREFUSED" % (n["ns_ip"], SERVE_PORT)})
                return m
            time.sleep(0.05)
        raise RuntimeError("connection not refused after stop: %s" % last)

    def server_alive(self):
        return self.proc is not None and self.proc.poll() is None
