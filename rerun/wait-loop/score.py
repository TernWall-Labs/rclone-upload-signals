#!/usr/bin/env python3
"""Scores the wait-loop test from raw records. Python 3 standard library only.

Usage: python score.py <results dir> <out results.txt> [<out per-trial.jsonl>]

Rules (plan.md, "Scoring", "The pass rule" and the v2 note):
- Valid trial: end_state finished, marker_ok, no heartbeat gap over 1 s, and for measured
  trials and controls: the loop ended by itself with exit code 0 and check1 started after
  the loop's end.
- Early: check1's verdict is not "complete" (a file missing, the wrong size or hash, or a
  check that could not read a file).
- After complete: L = start of the last continuous scan that found the remote incomplete and
  started before the loop ended; U = end of the first complete scan that started after L.
  "loop ran after complete" is reported both as loop_end - U (at least) and loop_end - L (at most).
- Pass: 0 early among valid measured trials (kinds m and u) with every cell at its planned
  count, lie and hold0 controls early in every trial, no_writes never early and no file on
  the server, every v2 failure case as expected (record_only cases excluded).
"""
import json
import os
import statistics
import sys

GAP_NS = 1_000_000_000
MESSAGE = "rclone did not finish in time"


def jl(path):
    out = []
    if not os.path.exists(path):
        return out
    with open(path, "rb") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    out.append({"_bad_line": True})
    return out


def lines(path):
    if not os.path.exists(path):
        return []
    return open(path, "rb").read().decode("utf-8", "replace").splitlines()


def hb_gap(tdir):
    rows = [r for r in jl(os.path.join(tdir, "heartbeat.jsonl")) if "mono_ns" in r]
    worst = 0
    for a, b in zip(rows, rows[1:]):
        worst = max(worst, b["mono_ns"] - a["mono_ns"], b.get("real_ns", 0) - a.get("real_ns", 0))
    return worst, len(rows)


def trace_stats(tlines):
    n = {"true": 0, "false": 0, "empty": 0, "other": 0}
    for line in tlines:
        if not line.startswith("+"):
            continue
        parts = line.split(" ", 1)
        if len(parts) > 1 and parts[1].startswith("zero="):
            v = parts[1][5:]
            if v == "true":
                n["true"] += 1
            elif v == "false":
                n["false"] += 1
            elif v == "":
                n["empty"] += 1
            else:
                n["other"] += 1
    return n


def window(scans, loop_end):
    """L and U as in the module doc. Returns (L_start, U_end) or Nones."""
    before = [s for s in scans if s["start_mono_ns"] <= loop_end]
    inc = [s for s in before if not s.get("complete")]
    if not inc:
        return None, None
    L = max(s["start_mono_ns"] for s in inc)
    after = sorted((s for s in scans if s.get("complete") and s["start_mono_ns"] >= L),
                   key=lambda s: s["start_mono_ns"])
    U = after[0]["end_mono_ns"] if after else None
    return L, U


def q(xs):
    if not xs:
        return "n/a"
    xs = sorted(xs)
    return "min %.2f, median %.2f, max %.2f" % (xs[0], statistics.median(xs), xs[-1])


def score_trial(d, res):
    tid = d["trial_id"]
    tdir = os.path.join(res, "trials", tid)
    r = {"trial_id": tid, "kind": d["kind"], "workload": d.get("workload"), "backend": d.get("backend"),
         "control": d.get("control"), "behaviour": d.get("behaviour"), "bash": d.get("bash"),
         "kill": d.get("kill"), "case": d.get("case"), "expect": d.get("expect"), "loop": d.get("loop"),
         "ran": os.path.exists(os.path.join(tdir, "trial.json"))}
    if not r["ran"]:
        return r
    T = json.load(open(os.path.join(tdir, "trial.json")))
    r["end_state"] = T.get("end_state")
    r["errors"] = T.get("errors")
    r["marker_ok"] = T.get("marker_ok")
    r["loop_file_sha256"] = T.get("loop_file_sha256")
    le = T.get("loop_end") or {}
    r["loop_ended_by_itself"] = le.get("ended_by_itself")
    r["loop_exit"] = le.get("exit")
    t0 = (T.get("t0") or {}).get("mono_ns")
    if t0 and le.get("mono_ns"):
        r["loop_s_after_t0"] = (le["mono_ns"] - t0) / 1e9
    if T.get("loop_start") and t0:
        r["loop_start_after_t0_ms"] = (T["loop_start"]["mono_ns"] - t0) / 1e6
    c1 = T.get("check1")
    if c1:
        r["check1_verdict"] = c1["verdict"]
        r["check1_after_loop_end"] = c1["start_mono_ns"] > le.get("mono_ns", 1 << 62)
        r["check1_start_after_loop_end_ms"] = (c1["start_mono_ns"] - le["mono_ns"]) / 1e6
        r["check1_files"] = c1.get("files")
        r["check1_expected"] = c1.get("expected")
        r["check1_bad_total"] = c1.get("bad_total")
        r["check1_why"] = c1.get("why_counts")
        r["early"] = c1["verdict"] != "complete"
    c2 = T.get("check2")
    if c2:
        r["check2_verdict"] = c2["verdict"]
        r["check2_bad_total"] = c2.get("bad_total")
        r["server_quiet"] = (T.get("server_quiet") or {}).get("quiet")
    mk = T.get("mount_kill")
    if mk and le.get("mono_ns"):
        r["kill_after_loop_end_ms"] = (mk["mono_ns"] - le["mono_ns"]) / 1e6
    if mk and t0:
        r["kill_after_t0_s"] = (mk["mono_ns"] - t0) / 1e9
    gap, nhb = hb_gap(tdir)
    r["heartbeat_worst_gap_ms"] = gap / 1e6
    r["heartbeat_lines"] = nhb
    scans = [s for s in jl(os.path.join(tdir, "scans.jsonl")) if "start_mono_ns" in s]
    r["scans"] = len(scans)
    if le.get("mono_ns") and scans:
        L, U = window(scans, le["mono_ns"])
        if L is not None:
            r["after_complete_at_least_s"] = (le["mono_ns"] - U) / 1e9 if U else None
            r["after_complete_at_most_s"] = (le["mono_ns"] - L) / 1e9
        else:
            r["after_complete_note"] = "no incomplete scan before the loop ended"
    tlines = lines(os.path.join(tdir, "loop.trace"))
    r["answers"] = trace_stats(tlines)
    r["message"] = any(l == MESSAGE for l in tlines)
    r["stderr_non_trace"] = [l for l in tlines if not l.startswith("+")][:5]
    olines = lines(os.path.join(tdir, "loop.stdout"))
    r["after_line"] = "after the loop: it finished" in olines
    r["stdout"] = olines[:5]
    rs = T.get("restored") or {}
    if rs.get("mono_ns") and t0:
        r["restored_after_t0_s"] = (rs["mono_ns"] - t0) / 1e9
    if T.get("complete_later") and t0:
        r["complete_later_after_t0_s"] = (T["complete_later"]["scan_end_mono_ns"] - t0) / 1e9
    if T.get("two_mount_calls"):
        r["two_mount_calls"] = [{"call": c["call"], "params": c["params"], "ok": c["ok"],
                                 "http_status": c.get("http_status"),
                                 "body": json.dumps(c.get("body"))[:300]} for c in T["two_mount_calls"]]
    if T.get("rc_probe"):
        r["rc_probe_127"] = T["rc_probe"].get("127.0.0.1")
    measured_like = r["kind"] in ("m", "u", "k")
    r["valid"] = bool(r["end_state"] == "finished" and r["marker_ok"] is not False
                      and r["heartbeat_worst_gap_ms"] <= GAP_NS / 1e6
                      and (r["behaviour"] == "no_rclone" or nhb > 0)
                      and (not measured_like or (r["loop_ended_by_itself"] and r.get("check1_after_loop_end")
                                                 and r.get("loop_exit") == 0)))
    return r


def main():
    res, out_txt = sys.argv[1], sys.argv[2]
    out_jl = sys.argv[3] if len(sys.argv) > 3 else None
    design = jl(os.path.join(res, "design.jsonl"))
    rows = [score_trial(d, res) for d in design]

    L = []
    w = L.append
    ok = True
    w("Wait-loop test: scored from %s" % res)
    w("Trials in design: %d. Ran: %d. Valid: %d." % (len(rows), sum(r["ran"] for r in rows),
                                                     sum(1 for r in rows if r.get("valid"))))
    shas = sorted({(r["loop"], r.get("loop_file_sha256")) for r in rows if r.get("loop_file_sha256")})
    w("Loop files run (name, SHA-256 on the sandbox):")
    for name, h in shas:
        w("  %-30s %s" % (name, h))
    inval = [r for r in rows if r["ran"] and not r.get("valid")]
    w("Invalid (kept, not counted): %d" % len(inval))
    for r in inval:
        w("  %s kind %s %s/%s end_state %s loop_by_itself %s exit %s check1_after_end %s hb_gap_ms %.0f errors %s"
          % (r["trial_id"], r["kind"], r.get("workload"), r.get("backend"), r.get("end_state"),
             r.get("loop_ended_by_itself"), r.get("loop_exit"), r.get("check1_after_loop_end"),
             r.get("heartbeat_worst_gap_ms", 0), (r.get("errors") or [])[:2]))
    notrun = [r["trial_id"] for r in rows if not r["ran"]]
    w("Not run: %d %s" % (len(notrun), " ".join(notrun)))
    w("")
    for kind, title, need in (("m", "Measured trials, loop v2, sandbox bash (Ubuntu 24.04)", 10),
                              ("u", "Measured trials, loop v2, minimal Ubuntu 24.04 tree (bash + curl + jq only)", 1)):
        w("== " + title)
        w("workload  backend  valid  early  kill  loop s after t0  |  loop s after complete: at least / at most")
        tot_v = tot_e = 0
        short = []
        for wl in ("large", "small", "rename", "replace"):
            for be in ("healthy", "slow", "stopped"):
                cell = [r for r in rows if r["kind"] == kind and r["workload"] == wl and r["backend"] == be
                        and r.get("valid")]
                e = sum(1 for r in cell if r.get("early"))
                tot_v += len(cell)
                tot_e += e
                if len(cell) < need:
                    short.append((wl, be, len(cell)))
                w("%-8s  %-7s  %5d  %5d  %4d  %s  |  %s / %s" % (
                    wl, be, len(cell), e, sum(1 for r in cell if r.get("kill")),
                    q([r["loop_s_after_t0"] for r in cell if "loop_s_after_t0" in r]),
                    q([r["after_complete_at_least_s"] for r in cell if r.get("after_complete_at_least_s") is not None]),
                    q([r["after_complete_at_most_s"] for r in cell if r.get("after_complete_at_most_s") is not None])))
        w("total valid %d, early %d" % (tot_v, tot_e))
        if tot_e:
            ok = False
            for r in rows:
                if r["kind"] == kind and r.get("valid") and r.get("early"):
                    w("  EARLY: %s %s/%s check1 %s why %s" % (r["trial_id"], r["workload"], r["backend"],
                                                             r.get("check1_verdict"), r.get("check1_why")))
        if short:
            w("cells short of their planned count (%d): %s" % (need, short))
            ok = False
        nc = [r["trial_id"] for r in rows if r["kind"] == kind and r.get("valid") and r.get("after_complete_note")]
        if nc:
            w("no incomplete scan before the loop ended (window not measurable): %s" % nc)
        allv = [r for r in rows if r["kind"] == kind and r.get("valid")]
        w("all cells, loop s after complete, at least: %s" % q([r["after_complete_at_least_s"] for r in allv
                                                                if r.get("after_complete_at_least_s") is not None]))
        w("all cells, loop s after complete, at most: %s" % q([r["after_complete_at_most_s"] for r in allv
                                                               if r.get("after_complete_at_most_s") is not None]))
        w("check1 start after loop end, ms: %s" % q([r["check1_start_after_loop_end_ms"] for r in allv]))
        w("loop start after time zero, ms: %s" % q([r["loop_start_after_t0_ms"] for r in allv
                                                    if "loop_start_after_t0_ms" in r]))
        w("")
    w("== Stop test (SIGKILL to rclone right after the loop ended, then check1, then check2 once the server was quiet)")
    kt = [r for r in rows if r["kind"] == "m" and r.get("kill") and r.get("valid")]
    w("trials: %d. check1 complete: %d. check2 complete: %d. server quiet reached: %d"
      % (len(kt), sum(1 for r in kt if r.get("check1_verdict") == "complete"),
         sum(1 for r in kt if r.get("check2_verdict") == "complete"), sum(1 for r in kt if r.get("server_quiet"))))
    w("kill sent after loop end, ms: %s" % q([r["kill_after_loop_end_ms"] for r in kt if "kill_after_loop_end_ms" in r]))
    for r in kt:
        if r.get("check2_verdict") != "complete" or r.get("check1_verdict") != "complete":
            w("  not complete: %s %s/%s check1 %s check2 %s" % (r["trial_id"], r["workload"], r["backend"],
                                                                r.get("check1_verdict"), r.get("check2_verdict")))
    w("")
    w("== Controls")
    for c, want_early in (("lie", True), ("hold0", True), ("no_writes", False)):
        cs = [r for r in rows if r["kind"] == "k" and r["control"] == c]
        v = [r for r in cs if r.get("valid")]
        e = sum(1 for r in v if r.get("early"))
        files_ok = all((r.get("check1_files") or 0) == 0 for r in v) if c == "no_writes" else True
        good = bool(v) and len(v) == len(cs) and (e == len(v) if want_early else e == 0) and files_ok
        if not good:
            ok = False
        w("%-9s planned %d valid %d early %d, expected %s -> %s" % (
            c, len(cs), len(v), e, "early in every trial" if want_early else "never early, no file on the server",
            "as expected" if good else "NOT as expected"))
        w("   loop s after t0: %s" % q([r["loop_s_after_t0"] for r in v if "loop_s_after_t0" in r]))
        for r in cs:
            w("   %s valid %s early %s check1 %s files %s bad %s why %s loop_s %.2f answers %s complete_later_s %s" % (
                r["trial_id"], r.get("valid"), r.get("early"), r.get("check1_verdict"), r.get("check1_files"),
                r.get("check1_bad_total"), r.get("check1_why"), r.get("loop_s_after_t0", -1), r.get("answers"),
                r.get("complete_later_after_t0_s")))
    w("")
    w("== v2 failure cases")
    cases = []
    for r in rows:
        if r["kind"] == "f" and r["case"] not in cases:
            cases.append(r["case"])
    for c in cases:
        cs = [r for r in rows if r["kind"] == "f" and r["case"] == c]
        exp = cs[0]["expect"]
        v = [r for r in cs if r.get("valid")]

        def good(r):
            if exp == "exit1_message":
                return bool(r.get("loop_ended_by_itself") and r.get("loop_exit") == 1 and r.get("message"))
            if exp == "exit0_complete":
                return bool(r.get("loop_ended_by_itself") and r.get("loop_exit") == 0
                            and r.get("check1_verdict") == "complete")
            if exp == "exit0_complete_after":
                return bool(r.get("loop_ended_by_itself") and r.get("loop_exit") == 0 and r.get("after_line")
                            and r.get("check1_verdict") == "complete")
            return True
        g = sum(1 for r in v if good(r))
        as_exp = len(v) == len(cs) and len(v) >= 3 and g == len(v)
        if exp != "record_only" and not as_exp:
            ok = False
        w("%-28s loop %-28s expect %-20s planned %d valid %d as expected %d -> %s" % (
            c, cs[0]["loop"], exp, len(cs), len(v), g,
            "record only" if exp == "record_only" else ("as expected" if as_exp else "NOT as expected")))
        for r in cs:
            w("   %s valid %s ended_by_itself %s exit %s message %s after_line %s loop_s %.1f check1 %s other_stderr %s"
              % (r["trial_id"], r.get("valid"), r.get("loop_ended_by_itself"), r.get("loop_exit"), r.get("message"),
                 r.get("after_line"), r.get("loop_s_after_t0", -1), r.get("check1_verdict"), r.get("stderr_non_trace")))
            if r.get("two_mount_calls"):
                for call in r["two_mount_calls"][2:]:
                    w("      %s %s ok %s status %s body %s" % (call["call"], call["params"], call["ok"],
                                                              call["http_status"], call["body"]))
    w("")
    w("== Behaviour")
    for r in rows:
        if r["kind"] != "x":
            continue
        w("%s %s workload %s backend %s loop %s valid %s" % (r["trial_id"], r["behaviour"], r.get("workload"),
                                                            r.get("backend"), r.get("loop"), r.get("valid")))
        w("   loop ended by itself: %s, exit %s, ran %.1f s after time zero, answers %s, message %s" % (
            r.get("loop_ended_by_itself"), r.get("loop_exit"), r.get("loop_s_after_t0", -1), r.get("answers"),
            r.get("message")))
        if "check1_verdict" in r:
            w("   check at loop end: %s, expected %s, bad %s %s" % (
                r["check1_verdict"], r.get("check1_expected"), r.get("check1_bad_total"), r.get("check1_why")))
        if r.get("complete_later_after_t0_s") is not None:
            w("   remote complete later, %.1f s after time zero" % r["complete_later_after_t0_s"])
        if r.get("rc_probe_127"):
            w("   rc on 127.0.0.1:5572: %s" % r["rc_probe_127"])
        w("   errors: %s" % (r.get("errors") or []))
    w("")
    w("PASS" if ok else "FAIL")
    w("Pass rule: 0 early among valid measured trials (m and u) with every cell at its planned count, every control"
      " as expected, every v2 failure case as expected (record_only excluded).")
    with open(out_txt, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(L) + "\n")
    if out_jl:
        with open(out_jl, "w", encoding="utf-8", newline="\n") as f:
            for r in rows:
                f.write(json.dumps(r, sort_keys=True) + "\n")
    print("\n".join(L))


if __name__ == "__main__":
    main()
