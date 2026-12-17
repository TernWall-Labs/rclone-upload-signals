# rclone upload signals: plan

> **Public copy.** Edits from our own file, and nothing else: approvals given in chat are written as dated approvals; the operator's PC is not named as one person's; the sandbox account's hour limits and its wallet are taken out; the pilot's measurements are taken out, and the dated method changes that came from them are kept. No rule about a trial, a signal or a score was changed. SHA-256 of the original: e495938827d16229dc145afa2c845558304963d31f525100db1ff8cd89ce6583.

Version 1.1, 16 December 2026. The full run is finished and its data has been seen. This version adds only the confirming run below. Version 1.0, which the full run ran under, is kept in `history/plan-1.0.md`.

Version 1.0, 15 December 2026, fixed for the full run. The pilot has run and its data has been seen. No full-run trial had started when this version was written. Draft 0.2, the version the pilot ran under, is kept in `history/plan-draft-0.2.md`.

It follows [the research standard](../../research-standard.md), draft 0.3. This file holds the rules that belong to this experiment only.

Tony Frontado, who led the experiment, approved the start on 14 December 2026. That covers this plan, the scripts, their review, test runs and the pilot. The full run starts only after the scripts pass review and the project lead releases it.

The scripts passed the review on 15 December 2026, on all six lines of the approval bar, after one recheck (`reviews/astra-full-run-bar-2026-12-15.md` and `reviews/astra-full-run-recheck-2026-12-15.md`). The project lead released the full run the same day, to start once the last test run had finished.

**Changed since draft 0.1.** GPT-6.3 Astra reviewed draft 0.1 on 15 December 2026 and found nine faults that would have blocked the run. The main ones were checked against the rclone source by script. Draft 0.1 is kept in `history/plan-draft-0.1.md`. The largest changes: the truth is now a direct check of the files, a trial no longer ends on a signal it is testing, the two write-back settings are treated as two different mechanisms, and a seventh signal was added.

## The question

A program writes files to an rclone mount and closes them. rclone uploads them in the background. A backup or shutdown script then has to decide when it is safe to unmount or stop rclone.

**Which status signal can that script trust to mean "every closed file is on the remote"?**

The kind of claim is a count: for each signal, in how many trials did it say "done" before the remote had every file.

## Why it is open

Checked on 14 December 2026 by GPT-6.3 Astra and Gemini 4 Neon, separately. Both found advice and bug reports. Neither found a test of the signals against the remote's real files. Quotes below were matched on the linked pages by `citecheck.py`.

- The counters exist: "This returns stats for the selected VFS." ([rclone rc](https://rclone.org/rc/))
- Users ask for this: "Currently, it is a hassle to make sure all data in the write cache is flushed before unmounting" ([rclone issue 8767](https://github.com/rclone/rclone/issues/8767))
- Writes have gone missing after an early unmount: "My problem is that no files were being created." ([rclone issue 7309](https://github.com/rclone/rclone/issues/7309))
- One part is already reported as a bug, found by Neon on 15 December 2026. With a write-back of zero the queue never sees the upload: "a synchronous store never registered a writeback item" ([rclone issue 10256](https://github.com/rclone/rclone/issues/10256)). That report, open since 5 November 2026, is about a rename landing under the old name. It does not measure the status signals.

## rclone facts this plan relies on

Read by script on 14 and 15 December 2026 from the rclone 1.76.1 source tag.

- A second call lists the queue: "This returns info about the upload queue for the selected VFS." ([rc.md at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/docs/content/rc.md))
- Uploads wait: "Time to writeback files after last use when using cache (default 5s)" ([vfs.md at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/vfs/vfs.md))
- rclone does not wait at exit: "these will be uploaded next time rclone is run with the same" ([vfs.md at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/vfs/vfs.md))
- A write-back of zero uploads at once inside the close step, not through the queue. The line under the comment "do synchronous writeback" is: "checkErr(item._store(item.c.ctx, storeFn))" ([item.go at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/vfs/vfscache/item.go))
- The upload starts from a step the writing program does not wait for: "It isn't called directly from userspace so the error is ignored by" ([handle.go at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/cmd/mount/handle.go))
- The docs give the retry limit as: "intervals up to 1 minute." ([vfs.md at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/vfs/vfs.md))
- The code gives it as: "maxUploadDelay = 5 * time.Minute // max delay between upload attempts" ([writeback.go at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/vfs/vfscache/writeback/writeback.go))
- Active transfers are listed by a third call: "an array of currently active file transfers" ([rc.md at v1.76.1](https://raw.githubusercontent.com/rclone/rclone/v1.76.1/docs/content/rc.md))

## What we expect

Written before any run, from reading the code. These are guesses. The runs decide.

1. **Write-back 0.** The upload runs inside the file's release step and never enters the queue. S1 to S5 will say "done" while the upload is still running. S6 may catch it.
2. **Write-back 5 s.** S1 will say "done" while a file is uploading, because a file leaves the queue count when its upload starts. S2 and S5 will not.
3. **`erroredFiles`** will stay at zero when uploads fail. In the code it counts cache clean-up errors.
4. **Write-back 0 with the backend down.** The file may not reach the remote at all before rclone is restarted, while every queue signal says "done". We are least sure of this one.
5. **Right after close.** The first poll may come before rclone has taken the file in, so even S2 may say "done" for a moment at write-back 5 s. We do not know how often.
6. **Rename at write-back 0.** Some renamed files may land on the remote under their temporary name, as rclone issue 10256 reports. If so, the remote never becomes complete and every signal that fired is early.

## What will not be claimed

- Nothing about cloud providers. The remote is rclone's own WebDAV server on the same machine.
- Nothing about other rclone versions, other backends, Windows or macOS.
- Nothing about files a program still holds open.
- Nothing about power loss or disk failure. The server, the kernel and the disk stay up in every trial.
- No signal is called "safe". The most a clean result says is "not seen early in n trials".
- No speed comparison between machines. Disk speed on boat.dev varied by about 13 times between machines in our check of 14 December 2026.

## The lab

- boat.dev sandboxes, size `default`. boat.dev was chosen as the lab on 14 December 2026.
- Ubuntu 24.04. rclone 1.76.1 from the official release, with its SHA-256 checked against the published list.
- Everything runs inside the sandbox. The WebDAV server sits in its own network namespace. No public port is opened. The sandbox firewall stays as boat.dev set it.
- Made-up data only. No name, email, company or client data goes on a sandbox.
- Sandboxes are named `tw-rclone-...` and created with `--no-env`. No sandbox from another project is touched.

## The exact setup

- **Server:** `rclone serve webdav <folder> --addr <namespace address>:8080`, with its own remote control API turned on inside the namespace and logging at DEBUG to a file. Every other setting stays at its default. Its cache is off by default.
- **Client:** `rclone mount` of a WebDAV remote with `vendor=rclone`, the trial's cache mode and write-back, a new cache folder, the remote control API on loopback with no login, and logging at DEBUG to a file. Every other setting stays at its default. Every flag is recorded.
- **Link:** a virtual cable between the mount and the server's namespace. The rule on it is the only thing that changes between backend states.

## One trial

Each trial uses a new mount process, a new cache folder, a new server process and a new remote folder. Every file name carries the trial ID, such as `twr-p01-b02-a031`.

1. Start the server, the watcher and the checker. The harness writes and deletes one marker file in the server's folder. The watcher must log it. This proves the watcher works in this trial and measures its delay.
2. Start the mount. Start polling.
3. Through the mount, create the trial's folder and list it, with the backend healthy. This is recorded.
4. Set the backend state.
5. Run the writer. It makes the files from a fixed seed and works out each SHA-256 from the bytes it generated, not by reading the mount.
6. **Time zero** is when the writer's last close or rename has returned with no error. One poll is sent at once at time zero. Polling then carries on.
7. Carry on until the trial ends (see "When a trial ends").
8. Stop the mount. Read and hash every file in the server's folder straight from disk.
9. Save the raw logs. Delete the trial's data files.

A heartbeat is written ten times a second. A gap of more than one second means the machine was frozen, and the trial is marked interrupted.

## What is varied

| Factor | Levels |
|---|---|
| Workload | `large`, `small`, `rename`, `replace` (below) |
| Cache mode | `writes`, `full` |
| Write-back delay | 0 s, 5 s |
| Backend | `healthy`, `stopped`, `slow` (below) |

That is 48 combinations.

**Workloads.**

- `large`: one new 512 MiB file, written in 1 MiB pieces, then closed.
- `small`: 500 new files of 64 KiB, from 4 writers at once, each file written and closed in turn.
- `rename`: 100 files of 1 MiB. Each is written under a name ending `.tmp`, closed, then renamed to its final name. The remote must hold the final names. Leftover `.tmp` files are counted and reported.
- `replace`: one 64 MiB file written 6 times. Each time it is opened with truncate, written with new bytes and closed. The waits between versions are 0.5 s and 5.5 s in turn. Only the last version must be on the remote. The logs show whether each rewrite landed during an upload.

**Backend states.**

- `healthy`: no rule on the link.
- `slow`: 100 ms round trip and 200 Mbit/s, set with `tc netem`.
- `stopped`: the server process is ended after step 3 and before the writer starts, so connections are refused. It is started again 30 s after time zero. If the writer has not finished after 180 s, the server is started anyway and the trial is recorded as a writer timeout.

## The signals

Each poll cycle makes three calls: `vfs/stats`, `vfs/queue` and `core/stats`. Each call is saved whole with its own send and receive time. The order of the three calls changes from cycle to cycle and is recorded.

| ID | The script believes "done" when |
|---|---|
| S0 | the writing program finished with no error (time zero itself) |
| S1 | `uploadsQueued` is 0 |
| S2 | `uploadsQueued` and `uploadsInProgress` are both 0 |
| S3 | S2, and `erroredFiles` is 0 |
| S4 | S3 on every poll for 10 s in a row, with no gap longer than 500 ms |
| S5 | `vfs/queue` returns a queue list, and the list is empty |
| S6 | S2, and `core/stats` in the same cycle lists no active transfer |

- A signal is scored at its first firing at or after time zero. If it later goes back to "busy", that is recorded.
- A call that fails or takes longer than 500 ms is "no reading". It never counts as "done". For S4 it restarts the 10 s.
- A `vfs/queue` reply with no queue list is "no reading", not an empty queue.

## The truth

**Complete** means every file in the writer's list is in the server's folder with the right size and the right SHA-256, read from disk and never through the mount.

A checker looks at the server's folder about ten times a second, and whenever the watcher sees a change. A check that has to hash a large file takes longer. Each check has a start time, an end time and a result. This gives a window for when the remote became complete:

- **L** is the start of the last check that found it incomplete.
- **U** is the end of the first check after that which found it complete.

The remote became complete somewhere between L and U. If a later check finds it incomplete again, the window moves.

The watcher's events and each file's change time on disk are kept as supporting evidence. They are not the truth.

### Part A, watching

Nothing is disturbed. Each signal gets one outcome per trial, from the send time and the receive time of the call that fired it:

- **Early.** The answer arrived before L. The signal said "done" and a check that started later still found files missing or wrong.
- **Not early.** The call was sent after U.
- **Too close to call.** Anything between.
- **Never fired.** The signal did not say "done" before the trial ended.

If the remote is still incomplete when the trial ends, the trial is marked "incomplete at the deadline". Every signal that fired in it is early.

### Part B, cutting

The harness waits for one signal. The moment it fires, the harness acts as a shutdown script would. One of three actions:

- `kill`: the mount process is killed at once.
- `term`: the mount process is sent the normal stop signal, as a service manager does.
- `unmount`: `fusermount3 -u`.

It records when the action started and returned, its exit code, when the mount point went away and when the process ended. It waits until the server shows no request in progress and its folder has been quiet for 10 s. Then it checks the files.

If the remote is not complete, the harness first saves a list of the server's files and a copy of rclone's cache records. Only then does it start the mount again with the same flags and cache folder, with the server up. The mount has up to 300 s to become ready (30 s in the pilot). Then the harness waits up to 120 s. The result before the restart and the result after it are reported separately.

## When a trial ends

Part A never ends on a signal it is testing. It ends when:

- the backend has been restored, if it was stopped, and
- the remote has been complete in every check for 20 s,

or at the deadline, 300 s after time zero. The pilot checks that 300 s is long enough.

## Controls

Five control trials in every block. They are extra trials, never one of the 48 combinations.

**Must be caught.**

- **A planted lie.** The polls go through a small proxy. It answers "nothing queued, nothing uploading, no transfers" on all three calls while the server is stopped and an upload is waiting. It keeps this up until S4 has had its 10 s. S1 to S6 must all come out early.
- **A changed byte.** After the remote is complete and the mount is stopped, one byte of one remote file is changed. The final check must report a wrong hash.
- **A deleted file.** The same, with one remote file deleted. The final check must report a missing file.
- Also, in every stopped-backend trial where the writer succeeded, S0 must come out early.

**Must not be caught.**

- **A late read.** A healthy trial where polling starts only after the remote has been complete for 60 s. S1 to S6 must come out "not early". S0 is not part of this control.
- **No writes.** The mount is up and nothing is written. The watcher must log nothing after its marker file, and no check may report a file.

If a control fails, the block is invalid. It is kept and reported as invalid. Its trials are not counted.

Before any run, the scoring script must also pass planted cases written by a second model: a watcher that lost events, a late watcher, a file of the right size with old contents, a signal that fires and then goes back to busy, an unmount that failed, and a reply that belongs to another trial.

## Size and schedule

Fixed before the full run. No trials are added after results are seen.

- **Part A:** 20 trials of each combination. 960 trials in 20 blocks.
- **Part B:** signals S0, S1, S2, S4 and S6, each with the three cut actions. One trial for each combination, signal and action. 720 trials in 15 blocks. Each block gives every combination one signal and one action in rotation. The rotation was changed on 15 December 2026, before the pilot, after the code review found that the first version gave every healthy trial in one block the same cut action.
- **Controls:** 5 in each of the 35 blocks. 175 trials.
- A block is one pass through all 48 combinations in random order, from a recorded seed, plus its controls.
- Four sandboxes run at once. Each gets full blocks, never one condition only.

**What counts as one observation.** One trial. Its processes, cache and folders are new. Trials on one machine still share that machine's speed, and a timing race can depend on speed. The signals in one trial are not separate observations of each other.

**How results are shown.** As x of n trials, split by write-back setting first, then by backend, workload, cache mode, sandbox and block, in run order. The two write-back settings are never added together. If sandboxes disagree, they are not added together either.

**What the counts can show.**

- A signal seen early even once in a clean trial is a real finding, with its raw logs.
- A signal never seen early is reported as "not seen in n trials", with the exact 95% upper limit for that one group. For a group of 20 trials that limit is about 14%. No pooled rate is claimed across workloads or settings.
- Part B has one trial in each cell. It can show a loss. It cannot show safety.

**The main comparisons,** fixed now: the six expectations above. Anything else found in the tables is exploratory until a fresh block confirms it.

**Precision.** No time is stated more finely than the window between L and U, or the gap between two polls, whichever is larger.

## Seen while building

On 15 December 2026 the trial scripts were tried out on boat.dev in eight test runs, 175 trial folders in all. These were checks of the scripts while they were being built and reviewed. None of it is a result. Two things seen then changed this plan before the pilot:

- With write-back 0 and the backend stopped, the `replace` workload hung in its second open until the server came back, in 4 of 4 tries. Those trials end as a writer timeout. The rule on void results above was reworded on 15 December 2026 so that such trials are reported and not treated as test faults.
- With write-back 0, the `rename` workload ran to the 300 s deadline in 8 of 8 tries that finished, 5 with a healthy backend and 3 with a slow one. The time estimate allows for this.

## The pilot

It runs first, on one sandbox. Nothing from it is added to the full run.

1. Two blocks of Part A and one block of Part B, with their controls.
2. The scoring script is tested on three saved cases: a real trial record, a trial with no events, and a record that looks right but belongs to another trial.
3. It measures:
   - how long each trial takes and its peak disk use
   - how often the first poll at time zero comes before rclone has taken the file in
   - whether writing works with the backend stopped
   - how many refused requests and retries happen in the 30 s the server is down, and whether a queued retry is ever reached
   - how wide the window between L and U is for each workload
   - the watcher's delay under the 500-file workload
   - how often a rewrite lands during an upload
   - how long each cut action takes with uploads running
4. **Does watching change the result?** Twelve combinations are also run with polls once a second and logging at INFO. The times to complete are compared with the normal trials.

The pilot may change the deadline, the outage length, the slow-link numbers, the workload sizes, the poll interval and the trial counts. Each change gets a dated note here before the full run starts. The original stays beside it.

**The pilot passes when** every control worked, every planned trial ended with a recorded outcome, the scoring cases passed and fewer than 1 in 10 trials were invalid.

## What the pilot showed

The pilot ran on 15 December 2026 as run `p01`, and it passed. Its measurements set up the full run and are not in this copy. None is a result and none is added to the full run.

**Changed for the full run, 15 December 2026:** the mount started again after a cut now has 300 s to become ready, not 30 s. The 120 s check still starts when it is ready. Test run `d72` tried this on boat.dev the same day: the combination that failed in the pilot now finished, with the mount ready after 207 s. Nothing else changes: the workloads, outage, slow link, poll interval, deadline and trial counts stay as they were.

**Two labels were tightened after the review, 15 December 2026.** A mount that dies by itself just before a cut is a harness error, never a cut. A file error from the writer is judged by the writer's own clock: at or before the 180 s limit it is a writer error, after it a writer timeout. Neither case happened in the pilot, and its result tables are the same with the updated scorer.

## Matching and accounting

- A record belongs to a trial when it carries that trial's ID, the mount's process ID and the boot ID, and its time is inside the trial. A record that could belong to two trials counts for neither.
- Each planned trial ends as one of: scored, writer error, writer timeout, setup failure, harness error or interrupted.
- An interrupted trial is run again under a new ID. Both are kept.
- A trial where the writer failed is not scored for S1 to S6. It is counted on its own line, by backend state, so that hard cases do not quietly drop out.
- A trial's start is written to disk before the writer begins. After any restart the runner checks the planned list against the finished and interrupted IDs.

**When results are void.** For one write-back setting, if more than 1 in 10 of its planned trials are invalid, interrupted, missing or ended in a harness error, or controls failed in two blocks, nothing is claimed for that setting. A trial where the writing program itself failed or timed out is not a fault of the test. It is counted and reported on its own line.

**The same result in a rerun.** A signal that was seen early must be seen early again at least once in the same group of a fresh block. A signal that was never seen early must stay at zero in the fresh block.

## The confirming run

Added on 16 December 2026, after the full run was scored and before any confirming trial ran. The project lead approved it the same day.

Four new sandboxes, runs `c01` to `c04`, new seed, same rclone, scripts, workloads and settings. Nothing from it is added to the full run's counts.

- **Four whole Part A blocks,** 192 trials, one block on each sandbox.
- **Three whole Part B blocks,** 144 trials.
- **Eight targeted blocks,** 368 trials. The mount is force-stopped the moment the writer is done (S0, `kill`), for every combination except `replace` at write-back 0 with the backend stopped, where the writer always times out. 128 of them are the case that gave the three exploratory failures: write-back 0, not `rename`.
- **Five controls in every block,** 75 trials.

779 trials in all. What each claim needs, fixed now:

| Claim from the full run | Confirmed if, in the fresh blocks |
|---|---|
| 1. Write-back 5 s: S4 was never early | S4 is early in 0 of 96 Part A trials |
| 2. Write-back 5 s: S1 and S2 can be early | each is early at least once in the workload where it was early before (S1 in all four, S2 in `replace`) |
| 3. Write-back 0: S0, S1, S2, S3 and S5 are early in every scored trial | the same again. If any trial differs, the claim becomes a count |
| 4. Write-back 0: S4 and S6 can be early | S4 at least once in each of `large`, `small` and `rename`; S6 at least once in each of `rename` and `replace` |
| 5. Write-back 0: `rename` never became complete | 0 of 24 Part A trials become complete |
| 6. Write-back 5 s: files missing after a cut all arrived after the restart | 0 trials, in whole and targeted blocks, still missing or wrong after the restart |
| 7. Write-back 0, not `rename`: a force-stop right after the writer is done can lose or damage a file for good | at least 1 of the 128 targeted trials is still missing or wrong after the restart. It is reported as x of 128, by workload |

**Added on 16 December 2026 while the confirming run was going,** before any of its results were downloaded or scored. In the full run's 480 Part A trials at write-back 5 s, the longest false "all done" reading (S3 true before L) lasted 0.4 s, counted by `scripts/analysis/false_quiet.py`. This was found after the data was seen, so it is exploratory.

| Claim | Confirmed if |
|---|---|
| 8. Write-back 5 s: a false "all done" is short | no false S3 stretch in the 96 fresh Part A trials lasts 1 s or longer |

A claim that is not confirmed is reported as not confirmed, beside the full run's number. For claim 7, a remote file with the wrong content is compared with the saved SHA-256 of each earlier version the writer made, so the report can say whether it is an old version.

## Recorded at the start and end of every block

- rclone version output and the SHA-256 of the binary
- operating system, kernel and `fuse3` version
- CPU model, memory, free disk, boot ID
- clock sync state
- a short CPU test and a short disk test
- every mount flag and server flag
- the script bundle's SHA-256

## How it runs with nobody present

- A launcher script on the operator's PC creates the sandboxes, copies the released script bundle in and starts the runner as a system service.
- The runner keeps a done-list, so it carries on after a machine move.
- Each sandbox has an auto-stop time. That is the off switch.
- A collector script on the operator's PC downloads the results, checks each file against the runner's SHA-256 list and deletes the sandbox. Results are collected within 14 days.
- No AI agent acts on a sandbox during a measured run.

The project lead's part is to release the scripts for the full run, after the review and the pilot. The project lead is not asked to read code.

## What is not built from the standard

The standard says nothing is published until rows 1, 2 and 5 of its "Build once" table are in place.

- **Row 1, the AI works with no logins.** Not built. The AI can reach the boat.dev account.
- **Row 2, a separate test runner.** Partly. The runner works alone on the sandbox and is reviewed by a second model, but an AI starts it from the same account.
- **Row 5, evidence the AI cannot change.** Not built. The collector keeps a fingerprint of every file, but the AI can reach the same folder.
- **Check cases written by a person.** The project lead does not write them. A second model that did not write the scripts wrote the planted cases, on 15 December 2026, without seeing the scoring script. The hash of its answer file was recorded before the scoring script was run against it.
- **The plan pushed to a remote.** The project has no code repository yet. The plan's SHA-256 and date are recorded in the evidence folder before the pilot.

Until rows 1, 2 and 5 are settled, results stay internal.

## When it stops early

- A control fails in two blocks. This is checked when results are collected, because the sandbox never scores. A stage with two failed control blocks is not followed by the next stage.
- More than 1 in 10 trials in a block are interrupted.
- The watcher fails its marker test in more than 1 in 10 trials.

## What comes out

1. A results file written by script, one line per trial, with the raw logs.
2. Tables: each signal as x of n trials, by write-back setting, backend and workload.
3. A plain answer for a shutdown script: which signal to wait for under which setting, and where each one failed.
4. The plan, scripts and data together, so an engineer can rerun it.
5. The result is written up whatever it is, including "the usual signal was never seen early".

## Before this is called complete

Added on 16 December 2026. After the confirming run is scored, the committee (Astra, Neon, Opus and Fable) reviews the whole experiment by the steps in `agent-briefing.md`. Data this run did not keep, to record next time: processor, memory, disk and network use during each trial, and a copy of any remote file that ends up wrong. Only its hash and size were kept.

**Done on 16 December 2026.** All four members passed all five lines: `committee/ruling.md`.

## Open

- A second backend, such as rclone's own S3 server, after the pilot.
- A check through rclone itself (`operations/hashsumfile`) as a slower signal to compare.
- Where the evidence is kept so that the AI cannot change it.
