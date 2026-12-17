# Wait-loop test: plan

> **Public copy.** Edits from our own file, and nothing else: the approval given in chat is written as a dated approval; the sandbox account's hour limits and its wallet are taken out; the sandbox's own name is shortened to its pattern. No rule about a trial or a score was changed. SHA-256 of the original: 40517ce1d508ebcb56e4a71a3b1694aaa4a755002fbeca08a6a3c9ceedd378ec.

Written 16 December 2026, before the first measured trial. Its SHA-256 is in `plan.sha256`.

## The question

The research page shows a bash loop under "What to do". It waits until rclone's `vfs/stats` shows `uploadsQueued` and `uploadsInProgress` both at zero on every answer for 10 s. `research/write-up/README.md` section 7 says a command shown on a page must have been run in the experiment's own setup. This test runs that exact loop in the first experiment's setup and counts the trials in which it finished before every file was on the server.

Authority: approved by the project lead on 16 December 2026, with a set limit of machine time.

## The loop tested

- `tools/extract_loop.py` takes the only code block under `## What to do` in `write-up/rendered.md`, byte for byte, into `loop/loop_v1.sh`. Hashes are in `loop/LOOP.json`.
- `loop_v1.sh` SHA-256 `573e307b5f44fdca7d51bf08d994c9d713908cf69da7a80b788481a8ad5add0f`, 807 bytes. It is run unchanged. Its URL already names port 5572, which is the port the harness gives the mount, so no port change is needed.
- Two variants, made by the same script, each one exact replacement: `loop_v1-lie.sh` (port 5574, the lie proxy) and `loop_v1-hold0.sh` (`hold_us=0`). They are used only in the controls.
- The loop runs as `bash -x <file>` with `PS4='+${EPOCHREALTIME} '`, so every step and every answer is on record with its time. The file itself is not changed.
- If the loop needs a fix, the fixed loop is named v2 and tested too, as its own set of trials.

## The setup

The first experiment's setup (`../plan.md`, "The lab", "The exact setup"), with its code copied unchanged into `sandbox/` (hashes in `evidence/copied-files.txt`): `backend.py` (server in its own network namespace, veth link, `tc netem`), `writer.py`, `watcher.py` and the marker test, `checker.py`, `proxy.py`, `heartbeat.py`, `poller.py`, `twrlib.py`.

- One boat.dev sandbox, size `default`, Ubuntu 24.04, named `tw-rclone-loop-...`, label `exp=rclone-upload-signals`, created with `--no-env`. A second, `w02`, only if the first must be replaced.
- rclone 1.76.1 from downloads.rclone.org, zip checked against the published SHA256SUMS.
- Server: `rclone serve webdav` in the trial's namespace, DEBUG log.
- Mount: `rclone mount :webdav,url=...,vendor=rclone: <mnt> --vfs-cache-mode writes --vfs-write-back 5s --cache-dir <new> --rc --rc-addr 127.0.0.1:5572 --rc-no-auth`, DEBUG log.
- Backend states as in the first experiment: `healthy`; `slow` (netem 50 ms each way, 200 Mbit/s); `stopped` (server ended before the writer starts, started again 30 s after time zero).
- Workloads as in the first experiment: `large`, `small`, `rename`, `replace`.
- New server, mount, cache folder and remote folder in every trial.

## One trial

1. Heartbeat, link, server, watcher, marker test (the watcher must log a marker file written and deleted in the server's folder), checker. The checker scans the server's folder about ten times a second all through the trial.
2. Mount, warm-up (make and list the trial folder), writer prepares its manifest from the seed, backend state set.
3. The writer writes. The moment it reports time zero (its last close or rename returned), the loop is started.
4. The harness watches the loop's process every 2 ms. When it exits, the loop's end time is taken.
5. Stop-test trials only: rclone gets SIGKILL at once.
6. **check1**: every file in the server's folder is read from disk and hashed afresh (the first experiment's `final_scan`). Its start time must be after the loop's end time.
7. Stop-test trials: wait until the server lists no transfer and its folder has had no change for 10 s (at most 90 s), then **check2**.
8. If check1 was not complete, the harness waits up to 120 s more and records when the remote became complete.
9. Everything is stopped, logs kept, data deleted.

A loop still running 300 s after time zero is ended and recorded as "did not end". That is reported as a fact, not a failure of the harness.

## Trial list

All in `evidence/design.jsonl` (SHA-256 `0affd9c3d7b139843a75577d64989e4b41d732732207b0386eb54ff1890ac513`), made by `tools/make_design.py` with seed 20261216. Trials 1 to 148 are in a shuffled order. The 8 behaviour trials come last.

| Kind | What | Count |
|---|---|---|
| m | Measured: 4 workloads x 3 backend states x 10, loop v1, sandbox bash | 120 |
| m, stop test | 2 of the 10 in every cell get SIGKILL to rclone right after the loop ends | 24 of the 120 |
| u | Measured: 1 per cell, loop v1 run inside a minimal Ubuntu 24.04 tree (`debootstrap --variant=minbase noble`) with only curl and jq added | 12 |
| k lie | The first experiment's planted lie: the loop asks a proxy that answers zeros while the server is stopped (forged for 15 s from time zero), `large`, `stopped` | 3 |
| k hold0 | The same loop with `hold_us=0`, `replace`, `healthy` | 10 |
| k no_writes | Mount up, nothing written | 3 |
| x | Behaviour, below | 8 |

**Behaviour trials.**

- `no_rclone`: nothing listening on port 5572. The loop is watched for 60 s.
- `rclone_dies` twice: `large`, healthy, rclone gets SIGKILL 2.0 s and 5.5 s after time zero. The loop is watched until 120 s after the kill.
- `keeps_writing` twice: a 16 MiB file is written and closed (time zero, the loop starts). Then the program keeps writing a second file for 60 s: `open` keeps it open and adds 1 MiB a second; `rewrite` opens it with truncate, writes 1 MiB and closes it every 2 s, 30 times. Watched for up to 300 s.
- `rc_defaults`: `small`, healthy, the mount started with only `--rc` (rclone's default address, no `--rc-no-auth`). Watched up to 120 s.
- `never_back` twice (`large`, `small`): the server is stopped and never started again. Watched for 300 s, then stopped.
- Behaviour trials also run the first experiment's poller once a second, to record what `vfs/stats`, `vfs/queue` and `core/stats` said.

## Scoring

By `analysis/score.py`, written before the run. It reads only the raw records.

- **Valid**: the trial finished, the marker was seen, the loop ended by itself (measured and controls), check1 started after the loop ended, and no heartbeat gap was over 1 s.
- **Early**: check1 was not complete: a file missing, the wrong size or hash, or a file that could not be read.
- **How long the loop ran after the server was complete**: from the continuous scans. L is the start of the last scan before the loop's end that found the remote incomplete. U is the end of the first complete scan after it. Reported as at least (loop end minus U) and at most (loop end minus L).
- Invalid trials are kept and listed with why. If a measured cell has fewer than its planned valid trials, replacement trials are run at the end if the time allows, and the report says so.

## The pass rule

PASS only if all of these hold:

1. 0 early among the valid measured trials (kinds m and u), with every cell at its planned count (10 for m, 1 for u).
2. The lie control is early in every trial.
3. The hold0 control is early in every trial.
4. The no-writes control is never early and check1 finds no file.

Anything else is FAIL, and the report says which part failed. The stop test and the behaviour trials are reported as facts and are not part of the pass rule.

A note written before the run: the first experiment found the false zero after the last close lasted under 0.12 s in the confirming run. With the hold at zero the loop still needs two zero answers about 0.1 s apart, so hold0 may not be early every time. If so, the control is reported as not as expected and the result is FAIL on rule 3, with the reason.

## Smoke trials

Before the measured run, a few smoke trials (run ID `s01`) check that the harness works on the sandbox. They are kept in `evidence/smoke/` and never counted.

## Time and safety

- The runner starts no new trial once its time limit is reached, set so that setup, collection and deletion fit inside the machine time set for the test.
- No billing, login, account or key command is used. No other sandbox is touched. No personal detail goes on the sandbox or in saved logs.
- The sandbox is deleted at the end, and its deletion confirmed.

## What comes out

- `evidence/`: limits, the create and delete replies (redacted), the design, the raw results of every trial, the host and minimal-tree versions.
- `analysis/results.txt` and `analysis/per-trial.jsonl` from `score.py`.
- `report.md`.

## Change, 16 December 2026: loop v2 (before any trial ran)

The orchestrator relayed the website review: the loop can run for ever when rclone has died, the port is wrong or more than one mount is active. The page will show v2, and **v2 gets the full set of measured trials**. No v1 trial had run when this change was made, so none is reported. The plan's earlier SHA-256 (`51a918b5ffbcf56e524c15fc377482e2bbd656029d56f2cc86809d74f458064f`) is kept in `plan.sha256` beside the new one.

**v2.** v1 with a time limit, the rule unchanged. Made by `tools/make_v2.py` from `loop/loop_v1.sh`, every change one exact replacement, recorded in `loop/LOOP-v2.json`:

- `limit=600            # give up after this many seconds` after the `url=` line.
- `end=$(( SECONDS + limit ))` right before `while :; do`, so the clock starts where the loop starts even when the lines are pasted into a longer script.
- First line inside the loop: `if (( SECONDS >= end )); then echo "rclone did not finish in time" >&2; exit 1; fi`.
- One fix to the text as given: `|| zero=` after the `curl | jq` line. Reason: in a script that starts with `set -euo pipefail` (common in longer scripts), a failed `curl` makes the assignment fail, and the whole script stops at once with curl's exit code and without the message. With `|| zero=` a failed call only counts as "not zero". The text as given is kept as `loop/loop_v2-as-given.sh` and tested in that setting too, to show the problem.
- The page text is `loop-v2.sh`, SHA-256 in `loop-v2.sh.sha256` (`7d524ef62342d1fab695f47d1a717f2c9481d982d5f365ff4cbfc2c124f6eb1e`).

**Trials now** (`evidence/design.jsonl`, 177 trials, new SHA-256 in `evidence/design.sha256`). The measured trials, the stop test, the minimal-tree trials and the controls are as above but run loop v2 (controls: `v2-lie`, `v2-hold0`, `v2`). The v2 failure cases run first, then the shuffled measured trials and controls, then the behaviour trials.

| Case (kind f, 3 each) | Loop file | Expected |
|---|---|---|
| rclone not running | v2, limit 20 | exit 1 and the message |
| rclone killed part way (`large`, SIGKILL 2.0, 3.5, 5.5 s after time zero) | v2, limit 30 | exit 1 and the message |
| wrong port (loop asks 5579, rclone on 5572) | v2, limit 30 | exit 1 and the message |
| two mounts served by one rclone process (`rclone rcd` and two `mount/mount` calls, remotes `twa:` and `twb:`), call names no mount | v2, limit 30 | exit 1 and the message |
| two mounts, the curl call names the mount: `--data-urlencode "fs=twa:"` | v2-named, limit 600 | ends normally with exit 0, check1 complete |
| v2 as given pasted into a `set -euo pipefail` script, rclone not running | strict wrapper, limit 20 | recorded only (expected to stop with curl's code and no message) |
| v2 pasted into a `set -euo pipefail` script, rclone not running | strict wrapper, limit 20 | exit 1 and the message |
| v2 pasted into a `set -euo pipefail` script, healthy `small` | strict wrapper | exit 0, the script's next line runs, check1 complete |

The short limits are set by script (`tools/make_v2.py`), and each variant's hash is in `loop/LOOP-v2.json`.

Behaviour trials now: `keeps_writing` (open, rewrite), `rc_defaults` (v2 with limit 60), `never_back` (`large`, `small`, v2 with limit 600, stopped after 300 s). The old `no_rclone` and `rclone_dies` behaviour trials are replaced by the failure cases above.

**Pass rule, added part.** 5. Every failure case comes out as expected in every trial, except the "as given" case, which is recorded only.

**Time.** The same limit of machine time. If the smoke trials show the full v2 set will not fit, nothing more is run and the orchestrator is told.
