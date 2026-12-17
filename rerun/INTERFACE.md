# rclone upload signals: script interface

Draft 0.2, 15 December 2026. This file is the contract between the three script sets. The design and its reasons are in [the plan](../plan.md), draft 0.2. Where this file and the plan disagree, stop and report it. Draft 0.1 is in `../history/`.

## The three script sets

| Folder | Runs on | Job | May use |
|---|---|---|---|
| `sandbox/` | the boat.dev sandbox (Ubuntu 24.04) | Runs trials and writes raw evidence. Decides nothing about results. | Python 3 standard library, rclone 1.76.1, `iproute2`, `fuse3`, `util-linux` |
| `analysis/` | any machine with Python 3.11 or newer | Reads raw evidence. Scores trials. Builds tables. | Python 3 standard library only |
| `pc/` | the operator's Windows PC (Git Bash, Python 3) | Creates sandboxes, copies the bundle in, starts the runner, collects results, deletes sandboxes. | Python 3 standard library, the `boat` CLI |

Rules for all three:

- No AI call anywhere. No network use except: downloading the pinned rclone release and Ubuntu packages during setup, and the `boat` CLI in `pc/`.
- `sandbox/` never scores a trial and never writes an outcome for a signal. `analysis/` never changes evidence.
- `sandbox/` and `analysis/` share no code. Each works out for itself when a signal fired. The only live decisions `sandbox/` makes are: when a trial ends, and in Part B when the one signal under test has fired.
- Every script takes its paths as arguments. Nothing is hard-coded to one user's home folder.
- Every script exits non-zero on failure and says why on stderr.
- Processes are tracked by PID file. Never `pkill -f`.
- `tc netem` is applied only to the trial's own virtual link, never to the sandbox's real interfaces (`ens3`, `enp7s0`, `wg0`).

## Clocks

Every recorded moment is a pair, taken together:

- `mono_ns`: `time.clock_gettime_ns(time.CLOCK_MONOTONIC)`
- `real_ns`: `time.clock_gettime_ns(time.CLOCK_REALTIME)`

Field names end in `_mono_ns` and `_real_ns`. Scoring uses `mono_ns`. `real_ns` is kept to compare against file change times on disk.

## Names

- Run ID: `<stage><NN>`, where stage is `d` (test run), `p` (pilot) or `f` (full run) and `NN` is the sandbox number. Example `p01`.
- Trial ID: `twr-<run>-b<BB>-<kind><NNN>`. Kind is `a` (Part A), `b` (Part B) or `k` (control). Example `twr-p01-b02-a031`.
- Every file a trial writes to the mount is inside a folder named with the trial ID.
- Sandbox name: `tw-rclone-<run>`.

## Paths on the sandbox

| Path | Holds | Saved by boat.dev |
|---|---|---|
| `/home/user/twr/bundle/` | the released script bundle, read-only after install | yes |
| `/home/user/twr/bundle/BUNDLE.sha256` | SHA-256 of every bundle file | yes |
| `/home/user/twr/results/<run>/` | all evidence for the run | yes |
| `/var/tmp/twr/<trial>/remote/` | the WebDAV server's folder | no |
| `/var/tmp/twr/<trial>/cache/` | rclone's cache folder | no |
| `/var/tmp/twr/<trial>/mnt/` | the mount point | no |

Data files under `/var/tmp/twr/<trial>/` are deleted when the trial ends. Evidence is never deleted on the sandbox. No log file is ever written inside a `remote/` folder.

## Fixed settings

These are the defaults. Each is written into every `trial.json`. Only `design.jsonl` may override one, by naming it in the trial's `settings` object.

| Name | Value |
|---|---|
| `poll_interval_ms` | 100 |
| `poll_timeout_ms` | 500 |
| `hold_s` (S4) | 10 |
| `max_gap_ms` (S4) | 500 |
| `tail_s` (complete for this long, then the trial ends) | 20 |
| `deadline_s` (after time zero) | 300 |
| `outage_s` (stopped backend: server returns this long after time zero) | 30 |
| `writer_timeout_s` | 180 |
| `quiet_s` (Part B: server folder quiet before the final check) | 10 |
| `restart_deadline_s` (Part B) | 120 |
| `scan_interval_ms` | 100 |
| `log_level` | `DEBUG` |
| `slow_link` | 50 ms delay each way, 200 Mbit/s |

Server: `rclone serve webdav <remote folder> --addr <namespace address>:8080 --rc --rc-addr <namespace address>:5573 --rc-no-auth`, logging at DEBUG to a file. Everything else at its default.

Client: `rclone mount :webdav,url=http://<namespace address>:8080,vendor=rclone: <mnt> --vfs-cache-mode <mode> --vfs-write-back <n>s --cache-dir <cache> --rc --rc-addr 127.0.0.1:<port> --rc-no-auth`, logging at DEBUG to a file. Everything else at its default.

## One trial, in order

1. Write `trial.json` with the planned part and `"state": "started"`. Flush it to disk.
2. Start the heartbeat, the server, the watcher and the checker.
3. Marker test: the harness creates and deletes `.twr-marker-<trial>` in `remote/`. The watcher must log both events.
4. Start the mount. Start the poller.
5. Warm-up, backend healthy: through the mount, create the trial folder and list it.
6. The writer prepares `manifest.jsonl` (it generates every file's bytes from the seed and hashes them). The checker loads the manifest.
7. Set the backend state. For `stopped`, confirm a connection to the server is refused before going on.
8. The writer writes. When its last close or rename has returned, it reports time zero to the runner at once. The poller sends one cycle at that moment (`"t0": true`).
9. `stopped` only: start the server again at time zero plus `outage_s`, or at writer start plus `writer_timeout_s`, whichever comes first.
10. Part A and controls: end when the backend is restored and every scan for `tail_s` has been complete, or at the deadline. Part B: see `cut.json`.
11. Stop the poller. Stop the mount (Part A: `fusermount3 -u`, then end the process if it is still there). Stop the watcher and checker. Run the final scan. Stop the server.
12. Write the last fields of `trial.json`, compress the logs, write `SHA256SUMS`, append to `done.jsonl`, delete the data files.

## Evidence layout

```text
results/<run>/
  run.json              run ID, stage, bundle hash, rclone hash, design hash, start
  hostinfo.jsonl        one record at run start, at each block start and end, and after any new boot
  design.jsonl          the planned trial list, in place before the first trial
  done.jsonl            one line per finished trial
  trials/<trial>/
    trial.json
    manifest.jsonl
    writer.jsonl
    polls.jsonl
    scans.jsonl
    events.jsonl
    backend.jsonl
    heartbeat.jsonl
    final.jsonl
    cut.json            Part B only
    serverpolls.jsonl   Part B only
    cache_state/        Part B only, when the remote was not complete after the cut
    restart.jsonl       Part B only, when the remote was not complete after the cut
    mount.log.gz
    serve.log.gz
    SHA256SUMS          SHA-256 of every other file in this folder
  DONE                  written last, holds the count of trial folders
  SHA256SUMS            SHA-256 of run.json, hostinfo.jsonl, design.jsonl, done.jsonl and every trial SHA256SUMS
```

All `.jsonl` files are UTF-8, one JSON object per line, flushed after every line.

### design.jsonl and the planned part of trial.json

```json
{"trial_id": "twr-p01-b02-a031", "run": "p01", "block": 2, "order": 17,
 "kind": "a", "control": null,
 "workload": "large", "cache_mode": "writes", "write_back_s": 5, "backend": "healthy",
 "signal": null, "cut_action": null, "seed": 1234567, "observe": "normal", "settings": {}}
```

- `workload`: `large` | `small` | `rename` | `replace`
- `cache_mode`: `writes` | `full`
- `write_back_s`: `0` | `5`
- `backend`: `healthy` | `stopped` | `slow`
- `signal` (Part B only): `S0` | `S1` | `S2` | `S4` | `S6`
- `cut_action` (Part B only): `kill` | `term` | `unmount`
- `control` (kind `k` only): `lie` | `flip_byte` | `delete_file` | `late_read` | `no_writes`
- `observe`: `normal`, or `reduced` (pilot only: polls once a second and `log_level` INFO)
- `seed`: the writer's seed for this trial

Workloads, exactly:

- `large`: one file, `open(O_WRONLY|O_CREAT|O_EXCL)`, 512 writes of 1 MiB, `close`.
- `small`: 4 writer processes, 125 files each, each file `open(O_WRONLY|O_CREAT|O_EXCL)`, one 64 KiB write, `close`, in turn.
- `rename`: 100 files in turn: open `fNNNN.bin.tmp` as above, one 1 MiB write, `close`, `os.rename` to `fNNNN.bin`.
- `replace`: one file, 6 versions. Each version: `open(O_WRONLY|O_CREAT|O_TRUNC)`, 64 writes of 1 MiB of that version's bytes, `close`. Waits after each close: 0.5 s, 5.5 s, 0.5 s, 5.5 s, 0.5 s.

No `fsync` in any workload.

### trial.json, added by the runner

- `state`: `started`, then `finished`
- `bundle_sha256`, `rclone_sha256`, `rclone_version`
- `boot_id_start`, `boot_id_end`
- `start_*`, `end_*` (both clocks)
- `mount_argv`, `serve_argv`, `mount_pid`, `serve_pids` (a list: the server may be started twice)
- `netem`: the exact `tc` commands used, or `null`
- every fixed setting in force
- `poll_via_proxy`: `true` only in the `lie` control
- `marker_ok`: whether the watcher logged the marker file, and `marker_delay_ns`
- `warmup_ok`
- `writer_start_*`, `t0_*`: time zero, both clocks, or `null` if the writer failed
- `backend_restored_*`: both clocks, or `null`
- `ended_by`: `complete_tail` | `deadline` | `cut` | `error`
- `end_state`: `complete` | `writer_error` | `writer_timeout` | `setup_failure` | `harness_error` | `interrupted`
- `errors`: a list of strings, empty when there were none

### manifest.jsonl

One line per file the remote must hold when the trial is complete. Written by the writer before it writes any file, from the bytes it generates, never by reading the mount.

```json
{"path": "twr-p01-b02-a031/f0001.bin", "size": 65536, "sha256": "..."}
```

For `replace` the manifest holds the last version only. `writer.jsonl` holds every version's hash.

### writer.jsonl

One line per step, in order, from each writer process:

```json
{"writer": 0, "op": "close", "path": "...", "version": null, "start_mono_ns": 1, "start_real_ns": 1,
 "end_mono_ns": 2, "end_real_ns": 2, "error": null}
```

`op` is `open`, `write` (one line per file or version), `close`, `rename` or `sleep`. The last line is `{"op": "t0", ...}` with both clocks, or `{"op": "failed", "error": "..."}`.

### polls.jsonl

One line per call. Polling starts when the mount is up and stops when the trial ends.

```json
{"cycle": 137, "pos": 0, "call": "vfs/stats", "t0": false,
 "send_mono_ns": 1, "send_real_ns": 1, "recv_mono_ns": 2, "recv_real_ns": 2,
 "ok": true, "http_status": 200, "body": {}, "error": null}
```

- Each cycle makes three calls: `vfs/stats`, `vfs/queue`, `core/stats`. `pos` is the call's place in the cycle (0, 1 or 2). The order rotates by one each cycle.
- `body` is the whole decoded reply. Nothing is dropped from it.
- A call that fails, or whose reply arrives after `poll_timeout_ms`, has `ok: false` and `body: null`.
- The cycle sent at time zero has `"t0": true` on its three lines.

### scans.jsonl

Written by the checker. It reads `remote/` from disk.

```json
{"seq": 88, "trigger": "timer", "start_mono_ns": 1, "start_real_ns": 1, "end_mono_ns": 2, "end_real_ns": 2,
 "expected": 500, "present": 498, "size_ok": 498, "hash_ok": 498, "extra": 0, "complete": false,
 "bad": [{"path": "...", "why": "missing"}]}
```

- `trigger`: `timer` | `event` | `final`
- `complete` is true only when every manifest path is present with the right size and the right SHA-256.
- A file is hashed only when its size is right. A hash may be reused from an earlier scan only if the file's inode, size, `mtime_ns` and `ctime_ns` are unchanged and its `ctime` is more than 2 s before the scan started.
- `bad` lists at most 20 paths, with `why`: `missing` | `size` | `hash`.
- `extra` counts files under the trial folder that are not in the manifest.
- Before the manifest exists, a scan has `expected: null` and `complete: false`.

### events.jsonl

Written by the watcher on `remote/` and every folder under it. New folders are added to the watch as they appear.

```json
{"read_mono_ns": 1, "read_real_ns": 1, "dir": "twr-p01-b02-a031", "name": "f0001.bin", "mask": ["IN_CLOSE_WRITE"], "cookie": 0}
```

- Watched: `IN_CREATE`, `IN_MODIFY`, `IN_CLOSE_WRITE`, `IN_MOVED_FROM`, `IN_MOVED_TO`, `IN_DELETE`, `IN_ATTRIB`. Reads are not watched.
- `read_*` is when the watcher read the event from the kernel, not when it happened.
- First line `{"watch": "started", ...}`, last line `{"watch": "stopped", "overflow": 0, ...}`. An `IN_Q_OVERFLOW` is written as an event and counted.
- The watcher buffers in memory and writes to the evidence disk from a second thread, so that writing its log does not slow its reading.

### backend.jsonl

One line per action on the server or its link: `serve_start`, `serve_stop`, `refused_confirmed`, `netem_set`, `netem_clear`, `serve_ready`, each with both clocks, the PID and the exact command.

### heartbeat.jsonl

One line every 100 ms with both clocks. The runner marks the trial `interrupted` if two lines are more than 1 s apart on either clock.

### final.jsonl

Written after the mount is stopped. First line `{"scan": "started", ...}`, last line `{"scan": "done", "complete": true, ...}`, each with both clocks. Between them, one line per file found under `remote/`:

```json
{"path": "twr-p01-b02-a031/f0001.bin", "size": 65536, "sha256": "...", "mtime_ns": 1, "ctime_ns": 1, "in_manifest": true}
```

Every file is listed, including partial and temporary ones. Every file is hashed afresh. In the `flip_byte` and `delete_file` controls, the change is made after the mount and the server's activity have stopped and before this scan, and is recorded in `backend.jsonl` as `planted_flip` or `planted_delete` with the path.

### cut.json (Part B)

```json
{"signal": "S2", "fired": true, "fired_cycle": 141, "fired_recv_mono_ns": 1, "cut_action": "term",
 "action_start_mono_ns": 2, "action_end_mono_ns": 3, "action_exit": 0, "action_error": null,
 "mount_gone_mono_ns": 4, "process_gone_mono_ns": 5, "forced_after_s": null,
 "server_idle_mono_ns": 6, "complete_after_cut": false, "restarted": true, "complete_after_restart": true}
```

- `kill` is `SIGKILL` to the mount process. `term` is `SIGTERM`. `unmount` is `fusermount3 -u <mnt>`.
- After `kill`, the harness clears the dead mount point with `fusermount3 -uz` and records it.
- If the mount process is still alive 60 s after `term` or `unmount`, it is killed, and `forced_after_s` is 60.
- If the signal has not fired by the deadline, `fired` is `false`, no action is taken, and the trial ends as in Part A.
- `stopped` backend in Part B: the server is still restored on schedule, before or after the cut.
- `serverpolls.jsonl` holds the server's own `core/stats` replies, polled from the cut until `server_idle_mono_ns`. The server is idle when it lists no active transfer and `remote/` has had no event for `quiet_s`.
- `complete_after_cut` and `complete_after_restart` are what the harness's checker saw. They are a convenience. The scorer works them out again from `final.jsonl` and `restart.jsonl`.

### cache_state/ and restart.jsonl (Part B)

Only when the remote was not complete after the cut:

1. Save `cache_state/listing.jsonl` (every file under `cache/` with size and times) and copy rclone's cache record files (the `vfsMeta` tree) into `cache_state/vfsMeta/`.
2. Make sure the server is up. Start the mount again with the same flags and cache folder.
3. Poll and scan as before, into `restart.jsonl`, until the remote is complete or `restart_deadline_s` passes. `restart.jsonl` holds poll lines, scan lines and at the end a full scan in the `final.jsonl` format, each line tagged with `"kind": "poll" | "scan" | "final"`.

## End states

- `complete`: the trial ran to its end and all evidence files were written.
- `writer_error`: the writer got an error from a file operation.
- `writer_timeout`: the writer did not finish in `writer_timeout_s`.
- `setup_failure`: a step before the writer failed (server, mount, marker test, warm-up).
- `harness_error`: any other harness failure.
- `interrupted`: the sandbox stopped, moved or froze during the trial. The runner writes this at the next start for any trial left in `"state": "started"`, then runs it again under a new ID with the next free number in that block.

Evidence is kept in every case.

## The lie control

`sandbox/` includes a small proxy for the mount's remote control API. In the `lie` control the poller talks to the proxy. From time zero until `hold_s` plus 5 s have passed, the proxy answers every `vfs/stats` call with all three counters at zero, every `vfs/queue` call with `{"queue": []}`, and every `core/stats` call with no `transferring` field, whatever rclone says. The backend is `stopped`, write-back is 5 s, workload `small`. The proxy logs the real reply beside the forged one in `proxy.jsonl`.

## What the scorer gives back

`analysis/score.py <trial folder>` prints one JSON object and exits 0, or exits non-zero if the folder is not a readable trial.

```json
{"trial_id": "...", "end_state": "complete", "valid": true, "invalid_reasons": [],
 "remote_complete_at_end": true, "L_mono_ns": 1, "U_mono_ns": 2,
 "signals": {
   "S0": {"outcome": "early", "fired": true, "send_mono_ns": 1, "recv_mono_ns": 1, "went_back": false},
   "S2": {"outcome": "not_early", "fired": true, "cycle": 141, "send_mono_ns": 2, "recv_mono_ns": 3, "went_back": false}},
 "cut": null,
 "control": {"name": null, "passed": null, "why": null}}
```

- Outcomes: `early` | `too_close` | `not_early` | `never_fired`, as the plan defines them from L and U.
- L is the start of the last incomplete scan. U is the end of the first complete scan after it. If no scan was complete, U is `null`, `remote_complete_at_end` is false and every fired signal is `early`.
- A signal that uses two calls (S6) fired over the span from the earlier send to the later receive.
- S4 fires at the receive time of the poll that completes `hold_s` of unbroken "done" readings with no gap over `max_gap_ms`.
- `valid` is false, with reasons, when: the marker test failed, the watcher overflowed, the heartbeat has a gap, there is a gap of more than 2 s between scans that is not explained by one long scan, the poll log has a gap of more than 2 s, a record carries another trial's ID, or any evidence file fails its `SHA256SUMS` line.
- `cut` (Part B): `{"signal", "action", "fired", "complete_after_cut", "missing", "wrong_size", "wrong_hash", "restarted", "complete_after_restart"}`.

`analysis/analyse.py <evidence folder> --out <folder>` scores every trial and writes `trials.csv` (one row per trial and signal) and the tables the plan names. It never pools the two write-back settings.

## Bundle and release

- The bundle is the `sandbox/` folder plus `BUNDLE.sha256`.
- `pc/launch.py` refuses a bundle whose files do not match `BUNDLE.sha256`.
- The runner writes the bundle hash into `run.json` and into every `trial.json`.

## The runner as a service

- Unit name `twr-runner.service`, enabled, `Restart=on-failure`.
- It reads `design.jsonl` and `done.jsonl` and carries on with the first trial that is not done.
- It writes `DONE` and the run's `SHA256SUMS` after the last trial, then exits 0 and does not start again.
- It never calls the `boat` CLI and holds no account key.

## Launch and collect contract

This is what `pc/` and `sandbox/` agree on.

1. **Design first.** `python sandbox/design.py --stage <d|p|f> --sandboxes <n> --seed <n> --blocks-a <n> --blocks-b <n> [--reduced <n>] --out <folder>` writes one `design-<run>.jsonl` per sandbox and a `design.sha256` file. It is pure Python and runs on the operator's PC. The same arguments always give the same files. Each block holds all 48 combinations in random order plus the five controls at random places. In Part B blocks, block `i` gives combination `c` the signal and action pair number `(c + i) mod 15`.
2. **Launch.** For each run, `pc/launch.py`:
   - checks the bundle against `BUNDLE.sha256`
   - checks the machine time left and refuses to start unless it covers the time asked for plus a reserve
   - creates one sandbox: `boat new --type default --no-env --name tw-rclone-<run> --ttl <ttl>`
   - copies the bundle to `/home/user/twr/bundle/` and the design to `/home/user/twr/results/<run>/design.jsonl`
   - runs `sudo bash /home/user/twr/bundle/install.sh --run <run>`
   - checks that `twr-runner.service` is active
   - writes `launch-<run>.json` locally: sandbox ID, name, size, TTL, bundle hash, design hash, both clocks, and the machine time reading
3. **install.sh** installs the packages and the pinned rclone, checks rclone's SHA-256 against the published list, writes `run.json`, and enables and starts `twr-runner.service`. Running it twice does no harm.
4. **Collect.** `pc/collect.py` acts only on sandbox IDs found in local `launch-<run>.json` files. It never lists, reads or changes any other sandbox. For each run it:
   - checks for `/home/user/twr/results/<run>/DONE`
   - downloads `/home/user/twr/results/<run>/` whole
   - checks every `SHA256SUMS` file against the downloaded bytes
   - writes `collect-<run>.json` with what it found
   - deletes the sandbox only when `--delete` is given and every check passed
5. **Local evidence folder.** `research/experiments/rclone-upload-signals/evidence/<stage>/<run>/`. After a clean collect, every file in it is set read-only.

## Clarified on 15 December 2026, after the launcher was built

- **Bundle hash** means the SHA-256 of the `BUNDLE.sha256` file itself. `launch.py`, `run.json` and every `trial.json` use that one value.
- **`BUNDLE.sha256`** is in `sha256sum` format, with paths relative to the bundle folder. A bundle file that is not listed counts as a mismatch.
- **`install.sh` must return within 600 s.** `launch.py` cannot wait longer for one command.
- **The service must still be active when `launch.py` checks it,** a few seconds after `install.sh` returns. The runner must not finish its whole design in under a minute; the stub design used in tests waits before it exits.
- `launch.py` adds the labels `exp=rclone-upload-signals` and `run=<run>` to the sandbox. `collect-<run>.json` is written to the state folder, beside `launch-<run>.json`.

## Rulings of 15 December 2026

Made by the orchestrator after the planted cases were written and before any scorer was run against them. They settle points the text above left open. Where a ruling and the text above differ, the ruling wins.

**Signals**

1. S4 is worked out from successful `vfs/stats` readings only. The hold starts at the receive time of the first reading where S3 is true. It is reset by a failed or late `vfs/stats` call, by a reading where S3 is false, or by a gap of more than `max_gap_ms` between two consecutive receive times. S4 fires at the receive time of the first reading that is at least `hold_s` after the hold's start.
2. `went_back` is true only when a later successful reading positively shows "busy". A failed call alone does not count.
3. A call counts only if it was sent at or after time zero.
4. S0 has no cycle. Its send and receive times are both time zero.

**The window**

5. Scans with `expected: null` are left out.
6. If no counted scan was incomplete, L is `null`. No signal can then be `early`. U is the end of the first complete scan.
7. Equality is not "before" or "after": a receive time equal to L, or a send time equal to U, gives `too_close`.

**Validity and scoring**

8. The scorer's output gains a field `scored`. `valid` is about the evidence: it is false only for the reasons listed under "What the scorer gives back" and in this section. `scored` is true only when `valid` is true and `end_state` is `complete`. When `scored` is false, `signals` is `null`.
9. A trial with `end_state` `writer_error`, `writer_timeout` or `setup_failure` and sound evidence is `valid: true`, `scored: false`.
10. If the files listed in `final.jsonl`, checked against the manifest by the scorer itself, disagree with the last counted scan in `scans.jsonl`, the trial is invalid. The `complete` field in `final.jsonl` is never trusted. The `flip_byte` and `delete_file` controls are the one exception (ruling 16).
11. Part B: if the scorer's own firing cycle for the signal under test differs from `cut.json`, the trial is invalid.
12. Every line of every `.jsonl` file in a trial folder carries three fields: `"trial_id"`, `"boot_id"` and `"mount_pid"` (the PID of the mount process in use when the line was written, or `null` before the mount exists). A line with another trial ID, or with none, makes the trial invalid. Every successful `vfs/stats` body must also name this trial's cache folder in `diskCache.path`; if it names another, the trial is invalid.
13. All settings in force are in `trial.json` under the one key `settings`.

**Part B output**

14. `remote_complete_at_end` is the state right after the cut, before any restart. Recovery is reported only in `cut.complete_after_restart`.
15. The scored `cut` object is: `signal`, `action`, `fired`, `action_exit`, `forced_after_s`, `action_succeeded` (exit code 0 and not forced), `complete_after_cut`, `missing`, `wrong_size`, `wrong_hash` (three whole numbers), `restarted`, `complete_after_restart`. If the signal never fired, `fired` is false and every later field is `null`.

**Controls**

16. `flip_byte` and `delete_file`: the control passes when the last counted scan was complete and the scorer's own check of `final.jsonl` shows exactly the planted damage (a wrong hash, or a missing file, at the path named in `backend.jsonl`). `remote_complete_at_end` is then false.
17. `late_read`: polling starts 60 s after the first complete scan and the trial ends 25 s after polling starts. It passes when S1 to S6 all fired and are all `not_early`. S0 is not judged.
18. `no_writes`: the manifest is empty. Time zero is a moment the runner records after the warm-up. The trial then watches for 30 s. It passes when the watcher logged no event after time zero and no scan after time zero reported a file. Signals are not judged.
19. `lie`: passes when S1 to S6 all fired and are all `early`.
20. A control that fails keeps `valid: true` if its evidence is sound. It reports `control.passed: false`. The block is then left out by `analyse.py`.

**Added after the scorer was built**

21. The three calls in a poll cycle are sent one after another, never at the same time.
22. `trial.json` carries `poller_stopped_mono_ns` and `checker_stopped_mono_ns`. The last poll and the last scan must each be within 2 s of its stop time.
23. Part B: the checker keeps running until the server is idle, so that a late upload is seen by a scan and not only by the final scan.
24. Reduced-observation trials (pilot only) set `poll_interval_ms` 1000, `max_gap_ms` 1500 and `log_level` INFO in their `settings`.
25. `trial.json` carries `rerun_of`: the ID of the interrupted trial this one replaces, or `null`.
26. The planted cases are stored under case names. To score one, copy it to a folder named with its trial ID. `analysis/planted-harness/score_wrap.py` does this.
27. A trial with `end_state` `setup_failure` is checked only for its checksums and for foreign trial IDs.

**Added after the trial scripts and the runner were built**

28. The mount's remote string quotes the address: `:webdav,url='http://<namespace address>:8080',vendor=rclone:`. Unquoted, rclone misreads it.
29. Names under `cache_state/vfsMeta/` have the characters `<>:"\|?*%` written as `%XX`, so that Windows can store them. Folders there are mode 755 and files 644.
30. `done.jsonl` has one writer, `run_all.py`. `run_trial.py` does not write to it.
31. `run_trial.py` marks a trial `interrupted` when the heartbeat has a gap over 1 s or the boot ID changed. `run_all.py` marks it when a trial was left in `"state": "started"`. In both cases `run_all.py` queues the rerun. The rerun's planned line goes in `design-reruns.jsonl`, and `design.jsonl` is never changed.
32. The run folder may also hold `runner.jsonl`, `reruns.jsonl`, `design-reruns.jsonl`, `trial-output/<trial>.log` and `STOPPED`. All are listed in the run's `SHA256SUMS`.
33. The bundle is built from a fixed list of files by `pc/make_bundle.py`. Tests and development logs are never in it. `run.json` holds the bundle hash under the key `bundle_sha256`.
34. Ruling 17 is changed: the `late_read` trial ends once the poller has run for `tail_s` with every scan complete. Ruling 18 is changed: in `no_writes` the warm-up only lists the mount's root and creates nothing.
35. A trial folder always holds every evidence file named for its kind, empty if need be. Before the manifest exists, a scan's `present`, `size_ok` and `hash_ok` are `null`.
36. `writer_timeout`: at writer start plus `writer_timeout_s` the server is restored. The writer gets 60 s more, then is ended.

**Added after the code review of 15 December 2026** (the review is in `../reviews/astra-code-review-2026-12-15.md`)

37. Part B rotation. The pair for a combination uses the combination's index in this order: backend, then workload, then cache mode, then write-back, with backend counting most. Call it `c2`. Block `i` gives the combination pair number `(c2 + i) mod 15`. This replaces the earlier rule, which gave every healthy trial in one block the same cut action.
38. Deadlines bind both sides. A reading received after the trial's deadline is not a firing, for the runner and for the scorer.
39. `flip_byte` and `delete_file`: the scan made after the damage goes only into `final.jsonl`, never into `scans.jsonl`. The control passes only when the final check shows exactly one difference, of the planted kind, at the planted path, from a file that was read without error.
40. A file that could not be read is a measurement error. It is never counted as a wrong hash. A scan or final check with a read error makes the trial a `harness_error`.
41. A scan may report `complete: true` only if every file it accepted was unchanged (inode, size, mtime, ctime) from before its hash was taken until the scan's last step.
42. `backend_restored_*` is set only after the server answered. If the server cannot be restored, the trial ends as `harness_error`.
43. A harness step that fails to measure something (the mount never went away, the server was never seen idle, the restart could not be set up, the final scan failed) makes the trial a `harness_error`. A cut action that fails is a result and is reported (ruling 15).
44. After `install.sh` has been started, `launch.py` never deletes the sandbox. It records the failure and leaves the sandbox for collection.
45. `launch.py` checks the whole stage, not one launch: the machine time already set aside for runs of the same stage that are still out, plus this one, plus the reserve, must fit the time left. A reading that is missing, negative or not a number is a refusal.
46. `collect.py` passes a run only when the launch record, `run.json`, the design, `done.jsonl`, the reruns and the trial folders all agree, and every file is covered by a `SHA256SUMS`. A run that ended with `STOPPED` is collected with `--partial` into its own folder and is kept out of the result tables.
47. `analyse.py` takes one stage at a time. It counts a trial only if its run passed every run check and the trial is in the design or the rerun list.
48. The stop rule "a control fails in two blocks" is applied after collection, by `analyse.py`. The sandbox never scores.

**Added after the joined test run of 15 December 2026**

49. When a trial ends, the runner compresses `polls.jsonl`, `scans.jsonl`, `events.jsonl`, `heartbeat.jsonl`, `writer.jsonl`, `proxy.jsonl`, `restart.jsonl` and `serverpolls.jsonl` with gzip, to the same name plus `.gz`, and removes the plain file. `SHA256SUMS` covers the compressed files. The scorer reads either form. A trial folder with both forms of one file is invalid. The joined test run wrote about 11 MB per trial uncompressed, which is too much for the full run.
50. Watcher records. A watch that could not be added is written as `{"watch": "error", "path": ..., "error": ...}`. The stop line carries `"errors": <count>` and `"drained": true` once every pending kernel event has been read. The scorer makes a trial invalid when `errors` is above 0, when an error line is present, or when `drained` is present and not true.
51. `proxy.jsonl` lines carry `req_mono_ns` (when the proxy received the request), `call`, `forged` (true or false), `upstream_ok`, `upstream_body` and `sent_body` (or the words `same as upstream body`). The proxy decides whether to forge from `req_mono_ns`. It writes its line even if the reply could not be sent. The `lie` control passes only if, as well as ruling 19, every poll sent inside the forging window has a forged proxy line, and at least one upstream `vfs/stats` body in that window shows an upload queued or in progress.
52. The `delete_file` control uses workload `small`, backend `healthy`, write-back 0.

**Added after the launcher and collector were fixed**

53. `done.jsonl` holds exactly one line for each closed trial, each with `"by": "run_all.py"`. An interrupted trial's line has `end_state` `interrupted` and `rerun_as` with the new trial ID.
54. `run.json` holds `run`, `bundle_sha256` and `design_sha256`. Each `reruns.jsonl` line holds `trial_id`, `rerun_of` and `planned`, and `planned` equals that trial's line in `design-reruns.jsonl`.
55. The run's `SHA256SUMS` covers `run.json`, `hostinfo.jsonl`, `design.jsonl`, `done.jsonl`, `runner.jsonl`, the rerun files, `STOPPED` if present, every file under `trial-output/` and every trial's `SHA256SUMS`. Nothing is written to those files afterwards. `DONE` and `STOPPED` never both exist.
56. Each stage uses one state folder for its launch and collect records: `research/experiments/rclone-upload-signals/evidence/state/<stage>/`.

**Added after the scorer was fixed.** These are shapes the scorer now relies on. The joined test run of 15 December 2026 already wrote them, except where marked new.

57. `writer.jsonl`: every line carries `writer` (the writer's number). The time-zero line carries `t0_mono_ns`. A `rename` line carries `to`. A `write` line carries `size` and `sha256`, and in `replace` also `version`, 1 to 6. Per path the steps are `open`, `write`, `close`, and in `rename` then `rename`. `small` has four writer numbers.
58. A file that could not be read: in `final.jsonl` its line has `"sha256": null` and a non-empty `"error"`. New: in `scans.jsonl` its `bad` entry has `"why": "read_error"`.
59. Every time in every evidence file lies between the trial's `start_mono_ns` and `end_mono_ns`.
60. Poll order: the call at place `p` of cycle `c` is the first full cycle's order moved on by `c` minus the first cycle's number. Cycle numbers go up by one. A call is sent only after the one before it was received. Only the last cycle in a file may be short.
61. `cut.json`: `fired_recv_mono_ns` is the firing time as the scorer works it out (for S6 the later receive of its two calls, for S0 time zero). For S0 `fired_cycle` is `null`. `action_exit` is a whole number, or `null` only with a non-empty `action_error`. Times run in order: firing, action start, action end; the mount and the process go away no earlier than the action start; the server is idle no earlier than those. When `fired` is false every later field is `null`.
62. The watcher's stop line carries its time as `mono_ns` and `real_ns`.
63. `no_writes`: the watcher's stop and the checker's stop are both at least 30 s after time zero. `writer.jsonl` holds one time-zero line.
64. A planted line in `backend.jsonl` carries `action`, `path` and both clocks.
65. The run's `design.jsonl` lists trials in the order they are to run.

**Settled when the second set of planted cases was first run** (102 cases; 94 passed, and the 8 that did not were all decided for the cases' reading)

66. In `flip_byte` and `delete_file`, a difference between the final check and the last scan is never an invalid reason. Ruling 39 judges it: anything other than exactly the planted damage fails the control, and the trial stays valid if its evidence is sound.
67. In `flip_byte` and `delete_file`, `remote_complete_at_end` is the state after the planted damage, so it is false when the control passes.
68. In `cut.json`, when `fired` is false, `cut_action` may be `null`. The planned action is in `trial.json`.

**Added after the sandbox scripts were fixed**

69. A scan's `bad` entry may have `"why": "changed"`: the file changed while it was being checked (ruling 41). Such a file counts with the wrong hashes, the scan is not complete, and it is not a measurement error. A scan line also carries `read_errors` (a count); above 0 it is a measurement error (ruling 40).
70. Extra fields the sandbox writes and nothing depends on: scan lines `hashed`, `hash_reused`, `changed_at_end`, `read_error_detail`; `polls.jsonl` time-zero lines `t0_signal_mono_ns`; `writer.jsonl` `cause` on a `failed` line and `notify_start_mono_ns` on the time-zero line; `proxy.jsonl` timing and status fields beyond ruling 51; `cut.json` `serverpolls_start_mono_ns`, `action_argv`, `server_idle_ack_mono_ns`, `server_idle_acks`; `trial.json` `backend_restore_failed`, `late_polls_not_counted`, `trial_dir_watch_ack_mono_ns`, `compressed`, `end_set_by`, `boot_id_end_set_by`.
71. For `unmount`, `action_end_mono_ns` is when `fusermount3 -u` returned. If it has not returned after 60 s it is ended and `action_exit` is `null` with `action_error` set.
72. The server counts as idle only on replies sent after the cut action ended and the mount and its process were gone.

**Added after the second code review of 15 December 2026** (in `../reviews/astra-code-review-2-2026-12-15.md`)

73. This changes ruling 69. A scan whose only reason for not being complete is one or more `changed` files is **unknown**: it shows neither that the remote was complete nor that it was not. L is the start of the last scan that positively found a file missing, the wrong size or the wrong hash. U is the end of the first complete scan after the last scan that was not complete for any reason, unknown scans included. Unknown scans stay in the evidence.
74. A scan may report `complete: true` only after one last pass in which every manifest file was checked again and none had changed, and that pass itself is repeated if any file changed during it. The final check uses the same rule.
75. Every observer must be shown to have covered the trial. The runner checks that the heartbeat, the poller, the watcher and the checker each started, stayed alive and stopped cleanly, and ends the trial as `harness_error` if one did not. `trial.json` carries a start time and a stop time for each. Poll cycles, scans and heartbeat lines carry sequence numbers with no gaps. The scorer makes a trial invalid when an observer's first record is more than 2 s after its start time, its last record more than 2 s before its stop time, its numbers have a gap, or its times are out of order with the trial's phases. The poller must be running before the writer starts, except in `late_read`.
76. Part B. The server is idle only if the newest server reply is idle and no newer reply or event shows activity. The scorer finds the idle reply itself in `serverpolls.jsonl` and checks the quiet time against `events.jsonl`. The restart's poller and checker fall under ruling 75. A cache record that could not be listed or read is a `harness_error`.
77. The three completion checks are the same in `run_all.py`, `collect.py` and `analyse.py`: the run's lists are read strictly, so a broken line is an error; every planned and rerun trial ID has exactly one done line and one folder with a readable, finished `trial.json` whose ID, planned factors, bundle hash and end state agree with the done line and the design; every interrupted trial has exactly one rerun and every rerun names an interrupted trial. Trials not yet run are allowed only in a run that ended with `STOPPED`.
78. Time zero is rebuilt only when every step the workload requires is in `writer.jsonl` with both clocks, its `size` and `sha256`, the right writer and the right order. A missing field makes the trial invalid.
79. The `lie` control's window is judged by when the proxy received each request. Each poll is matched to exactly one proxy line. A proxy line is forged exactly when its request time is inside the window. The body the poller logged must be the body the proxy sent. A poll sent inside the window but received by the proxy after it is not required to be forged.
80. In `final.jsonl` and in a scan's `bad` list, a path may appear once only. A planted line is recognised only by its `action` field.
81. `launch.py` enforces the plan's numbers and they cannot be lowered from the command line: the reserve and each stage's cap on machine time, size `default` for stages `p` and `f`, and the state folder of ruling 56. Time set aside for a run stays counted until its sandbox is confirmed deleted or stopped.
82. A partial run is never in a result table, a denominator or the void rule. `analyse.py` lists it separately.
83. Sandboxes are compared at the level of one full combination and one signal before any wider group is built. If they disagree there, no wider group that holds that combination prints a combined count for that signal. Part B results are shown per sandbox.
84. A remote control reply counts only if the whole HTTP reply arrived: the declared length was received, inside one overall deadline.
85. Shapes for rulings 73 to 79. Evidence written before this ruling cannot be scored, and the scorer keeps no older shapes.
   - `trial.json` gains `observers`, an object with the keys `heartbeat`, `watcher`, `checker` and `poller`, and in a Part B trial that reached the restart also `checker2` and `poller2`. Each value is `{"pid": 1, "started_mono_ns": 1, "started_real_ns": 1, "stopped_mono_ns": 2, "stopped_real_ns": 2, "exit": 0, "clean": true}`. `started_*` is the runner's clock when it had the observer's first record or ready line in hand. `stopped_*` is the runner's clock when it asked the observer to stop. `exit` is the observer's exit code. `clean` is true only if the observer was alive each time the runner checked it (at least once a second), was alive when asked to stop, and exited 0 inside its stop timeout. Any observer with `clean` false makes the end state `harness_error`.
   - `heartbeat.jsonl` `seq`, `scans.jsonl` `seq` and `polls.jsonl` `cycle` start at 0 and rise by exactly 1. Every poll cycle holds each `pos` exactly once. `events.jsonl` holds exactly one `"watch": "started"` line and one `"watch": "stopped"` line, each with `errors`.
   - The 2 s limits of ruling 75 apply to the heartbeat, the checker and the poller. For the watcher, the `started` line must be no later than `started_mono_ns` and the `stopped` line no earlier than `stopped_mono_ns`.
   - Every scan line in `scans.jsonl`, and the summary line in `final.jsonl`, gains `"why_counts": {"missing": 0, "size": 0, "hash": 0, "changed": 0}` and `"verdict"`: `complete`, `incomplete` (at least one file missing, wrong size or wrong hash) or `unknown` (not complete, and every file that is not right is `changed`). The counts are never cut short. The four counts plus the files that are right add up to `expected`. Each `bad` entry agrees with the counts, and `bad` holds every bad path when there are 20 or fewer. The scorer checks all of this and trusts `verdict` only when it agrees with the counts.
   - The poller sends the header `X-Twr-Poll: <cycle>-<pos>` on every request. `polls.jsonl` lines made through the proxy and `proxy.jsonl` lines both carry it as `poll_id`. This is the match used by ruling 79.
   - `cut.json` gains `server_idle_cycle`: the `cycle` of the `serverpolls.jsonl` reply the runner took as idle. `serverpolls.jsonl` cycles follow the same numbering rule as `polls.jsonl`.
   - Each line of `done.jsonl` carries `trial_id`, `end_state`, `bundle_sha256` and `by`.

**Added on 15 December 2026 after planted set version 3 and the launcher fixes** (points the builders marked as needing a ruling)

86. A file that could not be read is in none of the four `why_counts`. It is counted in `read_errors` and listed in `bad` with `"why": "read_error"`. The four counts, the files that are right and `read_errors` add up to `expected`. Such a scan has verdict `unknown`, and as before a `read_errors` above 0 is a measurement error.
87. A scan made before the manifest exists has `expected: null`, all four counts 0 and verdict `unknown`. It never counts for L or U.
88. An observer that was never started still has its entry in `observers`, with `pid`, `exit` and the four clocks null and `clean` false. In a trial that ended `setup_failure` this is expected and does not change the end state.
89. A cache record line that could not be listed or read carries a non-null `error`. Any such line means the trial is not scored, whatever end state `trial.json` gives.
90. In the `lie` control, proxy evidence that is missing, doubled or contradicts the poll log (no `poll_id`, an unknown `poll_id`, two proxy lines for one poll, a body that differs from the one the poller logged) makes the trial invalid. A forging mistake that is logged faithfully (a request received inside the window and not forged, or one forged outside it) leaves the trial valid and fails the control.
91. The forging window includes its start and not its end: a request received exactly 15 s after the start is outside.
92. A damage control with no line whose `action` is the planting action is invalid, not a failed control.
93. Ruling 56 applies to stage `d` too: its state folder is `evidence/state/d/`.
94. A `trial.json` that `run_all.py` writes for a trial that never wrote its own carries every key of a normal one that the collector and scorer read, `rerun_of` included.
95. A launch whose create step was unclear keeps its time counted until a person settles it.

**Added on 15 December 2026 after the second fix round** (stricter readings the fixers took, now accepted)

96. The scorer's readings listed in its fixer's report are the contract: a short last poll cycle is invalid (this ends ruling 60's allowance; the poller finishes its cycle on stop); a last counted scan that is unknown, or a final check with a `changed` count above 0, makes the trial invalid; `serverpolls.jsonl` holds one `core/stats` line per cycle from 0, is empty when the signal never fired, and its newest reply must be a successful idle reply; the quiet time is the `quiet_s` before the idle time, not counting an event exactly `quiet_s` before it, and runs on until the final check starts; when the signal never fired every later field of `cut.json` is null; the stop times of ruling 22 stay required next to `observers`; `writer_start_mono_ns` is required in every trial that got past setup; `poller2` and `checker2` start after the final check that follows the cut has ended; in the `lie` control every poll has exactly one proxy line whose request time is between the poll's send and receive; a run whose trial factors differ from its design fails as a whole; partial runs are also kept out of the blocks and the stop rule.
97. In ruling 75 "before the writer starts" means strictly before: an observer whose start time equals the writer's start time is too late.
98. Extra fields the sandbox writes and nothing depends on: scan and final lines `last_passes`; final summary `feed_error` (counts as a read error); `trial.json` `observer_notes`, `proxy_stopped`, `proxy_stop`, `writer_t0_seen_after_limit_mono_ns`, `writer_t0_after_restore`, `cache_state_vfsmeta_present`, `cache_state_errors`, `bundle_sha256_set_by`; `cut.json` `note`. `poll_id` is on every `polls.jsonl` line. `serverpolls.jsonl` lines carry `cycle` and `pos`, not `seq`.

**Added after the third code review of 15 December 2026** (in `../reviews/astra-code-review-3-2026-12-15.md`)

99. How long each observer must cover (finding 51). The scorer works the needed end out itself and does not take it from the runner. In Part A and in `late_read`: the last poll cycle, the last counted scan and the watcher's `stopped` line are no earlier than 2 s before the earlier of time zero plus `deadline_s` and the end of the complete tail (U plus `tail_s`). In `no_writes`: no earlier than 2 s before time zero plus 30 s. In Part B: the polls run to the reply that fired the cut, or to the deadline when nothing fired; the checker and the watcher run to the start of the final check. In every trial the heartbeat runs to the end of the last final check. The `stopped_*` clocks in `observers` for the poller and the checker are the same numbers as the stop times of ruling 22; the runner writes both from one clock reading and the scorer rejects a difference.
100. Part B idle (finding 53). The receive time of the reply named by `server_idle_cycle` is `server_idle_mono_ns`. The final check starts at or after that time and ends after it starts. Its start line and done line carry both clocks. The watcher's `stopped` line is no earlier than the final check's start.
101. Effective settings (finding 54). A trial's `settings` must equal the contract's fixed settings with that trial's design overrides applied, key for key and value for value, with numbers of the right type and above zero where a zero makes no sense. `run_all.py`, `collect.py`, `analyse.py` and `score.py` each check this from their own copy of the fixed settings.
102. One set of admission rules for `run_all.py`, `collect.py` and `analyse.py` (finding 55; this fills in ruling 77). (a) Every line of `design.jsonl`, `done.jsonl`, `reruns.jsonl` and `design-reruns.jsonl` is one JSON object; the file ends with a newline; no blank lines. (b) A planned record holds every planned key, the ones that may be null included: `trial_id`, `run`, `block`, `order`, `kind`, `control`, `workload`, `cache_mode`, `write_back_s`, `backend`, `signal`, `cut_action`, `seed`, `observe`. (c) End states are only the ones the contract names. (d) `settings_from_design` in `trial.json` equals the design's overrides. (e) A rerun names a different trial that ended `interrupted`; no trial is rerun twice; there are no loops; the rerun's planned record equals its parent's in every key except `trial_id`. (f) `rerun_of` in `trial.json`, in the done line and in `reruns.jsonl` are the same, and null for a trial that is not a rerun. (g) The trial record and the done line agree on ID, end state and bundle hash. A check that one program makes and another does not is a defect.
103. Mount and server (finding 56). The runner checks at least once a second that the mount process and the server process are alive whenever the trial's plan needs them: not during a planned outage, after a planned cut, or in shutdown. An unexpected death ends the trial as `harness_error`. The scorer checks `backend.jsonl` holds the action lines the trial's backend and controls need, in order, each with both clocks: the server start; for `stopped` the stop and the restore; for `slow` the link shaping being set and cleared.
104. Restart (finding 57). The runner accepts the restart as complete only after both `checker2` and `poller2` have written a first record. Restart polls follow the same gap rule as the main polls. `cut.json` `restart_mount_pid` equals the `mount_pid` on every restart line and differs from the first mount's. The recovery result comes only from the restart's final check; a last restart scan that is unknown does not make the trial invalid.
105. A writer process that fails during the grace time after its limit is a `harness_error`, not a `writer_timeout` (finding 58). A trial that ended `writer_timeout` is invalid if its own writer records show the workload finished inside `writer_timeout_s` (finding 63).
106. This corrects rulings 86 and 98 (finding 59). `feed_error` is a measurement error of its own and is not counted in `read_errors`. A final check with `read_errors` above 0 or a non-null `feed_error` makes the trial invalid. The scorer compares the final summary's counts and every `bad` path with the manifest and with the file lines of the same check. A scan with any read error has verdict `unknown`, also when other files are missing or wrong.
107. Scratch logs are never deleted while the trial's evidence folder is missing or cannot be read. The run stops instead (finding 60).
108. In the `lie` control every identity, timing and body check of ruling 90 is finished for every poll before any forging mistake is judged. Bodies are compared with types: `0` and `false` differ (finding 61).
109. A failed cache listing, stat or copy writes its row with a non-null `error` (ruling 89). The scorer checks the listing and the saved copies against each other in both directions, sizes included (finding 62).
110. Writer numbers and which writer writes which path are checked exactly as the contract's workload section gives them (finding 63).
111. When the signal never fired, `cut_action` in `cut.json` is null; this ends the allowance in ruling 68. Every `serverpolls.jsonl` line has `pos` 0. Every `polls.jsonl` line's `poll_id` is checked against its `cycle` and `pos` (finding 64).
112. A scan from before the manifest must have exactly the shape of ruling 87 (finding 65).
113. A `trial.json` written by `run_all.py` for a trial that left none holds every key of a normal one, with null where the value is not known, and never an invented time. A Part B trial closed this way gets a `cut.json` in the never-fired shape (finding 66; this fills in ruling 94).
114. Time set aside for a run is released only by a reply that names the recorded sandbox ID and gives its state as deleted or stopped. An error, a not-found reply, a reply about another sandbox or a state of `deleting` keeps the time counted (finding 52). `collect.py` takes only the state folder of ruling 56.

**Added on 15 December 2026 after the third fix round's launcher report**

115. This adds one more way to release time under ruling 114, because the real `boat info` answers only "not found" for a sandbox that has been deleted. A sandbox counts as confirmed deleted when all of these hold in one check: (a) the state folder holds our own `boat delete` reply for that run, exit 0, naming the recorded sandbox ID as its target; (b) `boat info <id> --json` answers with a JSON object whose `code` is `not_found` and whose `status` is 404; (c) straight after, `boat list --all --json` exits 0, is one JSON object with a `sandboxes` list and every page read, and no entry has the recorded ID; (d) straight after, the machine time reading exits 0 and parses. Any other reply to any of the four keeps the time counted. The release record names all four replies.
116. In ruling 102 (b) the planned keys also include `settings`, the trial's overrides (an object, empty when there are none). A `trial.json` written by `run_all.py` under ruling 113 holds the full effective `settings` (the fixed settings with the overrides applied), `settings_from_design` and `rerun_of`.

**Added on 15 December 2026 after the third fix round**

117. A trial that ended `writer_timeout` or `writer_error` is valid and not scored, as before. It stops while files may still be moving, so its last scan is not compared with the final check (rulings 10 and 73 do not apply to it). Every other check still applies.
118. Shapes from the third fix round. A cache listing row that failed is `{"path": "...", "dir": true, "size": null, "mtime_ns": null, "ctime_ns": null, "atime_ns": null, "error": "list: ..."}`; `dir` may be true, false or null; `error` starts `list:`, `lstat:` or `copy:`. `settings` always holds `slow_link`. A `cut.json` written by `run_all.py` has every cut field null, `fired` false, the planned `signal` and a `note`. In ruling 99 the tail is measured from the later of U and time zero, and the heartbeat may end up to 1 s before the end of the last final check. In Part B the checker and the watcher are asked to stop after the final check starts, as ruling 99 says, and are not held to the Part A end. A trial whose remote is found incomplete again after the tail ended is invalid.
119. A confirmed delete under ruling 115 leaves the collect status `collected` with `deleted: true` and a release record whose `how` is `deleted_not_found_unlisted`. `collect.py --settle --run <run>` redoes the ruling 115 check for a run already collected and makes no delete, stop or create call.

**Added on 15 December 2026 after the pilot re-check** (in `../reviews/astra-pilot-recheck-2026-12-15.md`)

120. `launch.py` lists the state folder in a way that fails loudly. If the folder exists and cannot be listed or read, the launch is refused (finding 67). Only a folder that does not exist at all counts as holding no launches.
121. A stop signal or an unexpected error in the trial's steps ends the trial as `harness_error` whatever end state had been set before it, `writer_timeout` included. Only `interrupted` is kept (finding 68).
122. Left for the full-run review, not the pilot: findings 69 to 74 of the pilot re-check.

**Added on 15 December 2026 after the first run of planted set version 4** (450 of 505; the 55 misses came from the points below)

123. This replaces the stop-time parts of rulings 99, 100 and 118. One sentence of ruling 118 was wrong: the runner stops the checker just before the final check, not after it starts.
   - The needed end E. Part A and the `lie`, `flip_byte` and `delete_file` controls: the earlier of time zero plus `deadline_s` and the tail's end, where the tail starts at the later of U and time zero and lasts `tail_s`. `late_read`: the same, but the tail starts no earlier than the first poll's send time (ruling 34). `no_writes`: time zero plus 30 s. Part B where the signal fired: for the poller, the receive time of the reply that fired the cut; for the checker and the watcher, the start of the final check that follows the cut. Part B where nothing fired: time zero plus `deadline_s` for all three, as in Part A.
   - The last poll, the last counted scan and the watcher's `stopped` line are no earlier than E minus 2 s. The runner's stop request for each (`stopped_mono_ns` in `observers`) is also no earlier than E minus 2 s.
   - One exception, with no allowance: in Part B where the signal fired, the watcher's `stopped` line and its stop request are at or after the start of the final check (ruling 100).
   - The last heartbeat line and the heartbeat's stop request are no earlier than 1 s before the end of the last final check.
   - The `stopped_*` clocks in `observers` for the poller and the checker equal the stop times of ruling 22, as ruling 99 says.
124. The last sentence of ruling 118 is withdrawn. Scans that find the remote incomplete again after a complete stretch are scored like any others: L is still the start of the last scan that found it incomplete.
125. The 2 s poll gap rule, for the main polls and for the restart polls, is measured between the send times of consecutive poll lines, not between cycle starts.
126. This narrows ruling 105. Only a writer process that ended with neither a completion line nor a `failed` line is a `harness_error`. A writer that reports a file error after its time limit has passed leaves the trial a `writer_timeout`, valid and not scored.
127. Readings taken by the planted set's author and accepted: in `no_writes` the control still needs the full 30 s of ruling 63 to pass, while the evidence allowance of ruling 123 only keeps the trial valid; a writer whose last successful close is exactly at its limit finished in time; in the `small` workload writer n writes the n-th block of 125 consecutive file numbers.
128. In `late_read` the 60 s wait is measured from U as ruling 73 defines it. A scan that is unknown inside those 60 s moves U, so the control then fails (the trial stays valid). The tail of ruling 123 starts at the first poll's send time, which the scorer reads from `polls.jsonl`, not at any start time the runner wrote.

**Added on 15 December 2026 after the first run of planted set version 4.1** (535 of 538)

129. Ruling 23 stands beside ruling 123. After a cut that fired, the runner's stop request for the checker is at or after `server_idle_mono_ns`. The 2 s allowance of ruling 123 applies to the checker's last scan only, measured back from the start of the final check.
130. A trial that ended `writer_timeout` is invalid when its own writer records show a file error that ended at or before the writer's limit: that is a `writer_error` (this completes rulings 105 and 126).

**Added on 15 December 2026 after the pilot**

131. The mount started again after a cut has 300 s to become ready, not 30 s. At write-back 0 rclone uploads the files left in its cache one at a time before that mount is ready: in pilot trial `twr-p01-b03-b015` that had run for 40 s with 96 of 500 files sent when the 30 s limit ended the trial. A first mount still has 30 s. The 120 s of the restart check still count from the moment the mount is ready. A restart mount that is not ready after 300 s is a `harness_error`, as before.

**Added on 15 December 2026 after the full-run review**

132. The mount must still be alive at the moment of the cut. The runner checks it immediately before the action. A mount that died by itself before that is a `harness_error` (rulings 103 and 121), and `cut.action_start_mono_ns` stays null.
133. This completes rulings 126 and 130. A file error the writer reports is judged by the writer's own clock, whenever the runner sees it: the latest end time of its failed steps, against `writer_start_mono_ns` plus `writer_timeout_s`. At or before the limit the trial is a `writer_error`. After it the trial is a `writer_timeout`. A trial whose label contradicts this, in either direction, is invalid.

**Added on 16 December 2026 for the confirming run**

134. Stage `c` is the confirming run: runs `c01` to `c99`, state folder `evidence/state/c/`, size `default`, its own cap on machine time, the same reserve. Its blocks are whole, as in stage `f`, except that a Part B block may be targeted: every trial has signal `S0` and cut `kill`, each combination appears at most once and all five controls are there. Rulings that name stages `p` and `f` apply to `c` too. `install.sh` reads rclone's version without a pipe. Scoring is unchanged: `score.py` only learned to read `c` in a trial ID.
