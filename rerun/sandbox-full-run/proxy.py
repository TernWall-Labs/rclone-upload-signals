#!/usr/bin/env python3
"""Lie proxy for the `lie` control. Sits between the poller and the mount's
remote-control API.

Usage: proxy.py --listen-port P --upstream-port Q --t0-file F --forge-s 15 --out proxy.jsonl

Before time zero it passes replies through. From time zero (SIGUSR1, then
it reads the t0 file) until --forge-s seconds have passed it answers:
  vfs/stats  -> the real reply with uploadsQueued, uploadsInProgress and
                erroredFiles set to 0
  vfs/queue  -> {"queue": []}
  core/stats -> the real reply without its "transferring" field
whatever rclone says. Each request is logged with the real reply beside
the forged one (ruling 51: req_mono_ns, call, forged, upstream_ok, upstream_body,
sent_body), and the choice to forge is made from req_mono_ns, when the request
arrived. The line is written even if the reply could not be sent.

Ruling 79 and 85: each line carries poll_id, the poller's X-Twr-Poll header, so each poll
matches exactly one proxy line. A line is forged exactly when its request time is inside the
window [t0, t0 + forge_s). Time zero is known only from the t0 file the writer writes just
after its last close returns, so the choice is made after the upstream reply is in hand,
reading the t0 file again if it was not known yet. Time zero is never guessed.
"""
import argparse
import copy
import http.server
import json
import os
import signal
import threading

import twrlib


def forge(call, real):
    if call == "vfs/stats":
        body = copy.deepcopy(real) if isinstance(real, dict) else {}
        dc = body.get("diskCache")
        if not isinstance(dc, dict):
            dc = {}
            body["diskCache"] = dc
        dc["uploadsQueued"] = 0
        dc["uploadsInProgress"] = 0
        dc["erroredFiles"] = 0
        return body
    if call == "vfs/queue":
        return {"queue": []}
    if call == "core/stats":
        body = copy.deepcopy(real) if isinstance(real, dict) else {}
        body.pop("transferring", None)
        return body
    return real


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen-port", type=int, required=True)
    ap.add_argument("--upstream-port", type=int, required=True)
    ap.add_argument("--t0-file", required=True)
    ap.add_argument("--forge-s", type=float, required=True)
    ap.add_argument("--timeout-ms", type=int, default=450)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()

    log = twrlib.Jsonl(a.out)
    state = {"t0": None}
    lock = threading.Lock()
    up = twrlib.RcClient("127.0.0.1", a.upstream_port, a.timeout_ms / 1000.0)

    def read_t0():
        try:
            with open(a.t0_file) as f:
                m, r = f.read().split()
            return int(m)
        except (OSError, ValueError):
            return None

    def load_t0(*_):
        t0 = read_t0()
        if t0 is not None:
            state["t0"] = t0

    signal.signal(signal.SIGUSR1, load_t0)

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *args):
            pass

        def do_POST(self):
            # Ruling 51: forging is decided by when the request arrived (req_mono_ns), and
            # the line is written even when the reply cannot be sent.
            rm, rr = twrlib.clocks()
            poll_id = self.headers.get("X-Twr-Poll")
            n = int(self.headers.get("Content-Length") or 0)
            req = self.rfile.read(n) if n else b"{}"
            call = self.path.lstrip("/")
            try:
                params = json.loads(req or b"{}")
            except ValueError:
                params = {}
            with lock:
                res = up.call(call, params)
            t0 = state["t0"]
            if t0 is None:
                t0 = read_t0()       # the signal may not have been handled yet
                if t0 is not None:
                    state["t0"] = t0
            forging = t0 is not None and t0 <= rm < t0 + int(a.forge_s * 1e9)
            real = res.pop("_raw_body", None)
            if forging:
                sent = forge(call, real if res["ok"] else None)
                status = 200
            elif res["ok"]:
                sent, status = real, 200
            else:
                sent, status = {"error": res["error"]}, 502
            send_ok, send_err = True, None
            try:
                data = json.dumps(sent).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                self.wfile.flush()
            except Exception as e:  # noqa: BLE001 - recorded below
                send_ok, send_err = False, "%s: %s" % (type(e).__name__, e)
                self.close_connection = True
            finally:
                sm, sr = twrlib.clocks()
                log.write({"call": call, "poll_id": poll_id, "req_mono_ns": rm, "req_real_ns": rr, "forged": forging,
                           "upstream_ok": res["ok"], "upstream_body": real,
                           "upstream_http_status": res["http_status"], "upstream_error": res["error"],
                           "upstream_send_mono_ns": res["send_mono_ns"], "upstream_recv_mono_ns": res["recv_mono_ns"],
                           "sent_status": status,
                           "sent_body": sent if (forging or status != 200) else "same as upstream body",
                           "sent_ok": send_ok, "send_error": send_err,
                           "reply_mono_ns": sm, "reply_real_ns": sr, "t0_mono_ns": t0,
                           "forge_until_mono_ns": (t0 + int(a.forge_s * 1e9)) if t0 is not None else None})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", a.listen_port), H)
    srv.daemon_threads = True

    def on_term(*_):
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    srv.serve_forever(poll_interval=0.1)
    log.close()


if __name__ == "__main__":
    main()
