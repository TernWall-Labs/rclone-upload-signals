# Which rclone signal means every closed file is uploaded?

The plan, scripts, data and results of an experiment by [TernWall Labs](https://ternwall.com), run on 15 and 16 December 2026 with rclone v1.76.1 on Ubuntu 24.04.

Full write-up: https://ternwall.com/research/rclone-upload-signals

## The question

A script writes files to an `rclone mount`, closes them, then unmounts or stops rclone. rclone uploads closed files in the background. If the script stops rclone too soon, files are not on the remote yet. Which of rclone's status signals can the script trust to mean that every closed file is there?

## The answer

Ask `vfs/stats` every 0.1 seconds. Wait until `uploadsQueued` and `uploadsInProgress` have both read zero on every answer for 10 seconds in a row.

> **Correction, 17 December 2026. This rule can be wrong.** It fails when a program changes part of a large file that is not in the rclone cache. rclone then downloads the rest of the file before it queues the upload, and both counters read zero during that time. In one check, a small edit to a 64 MiB file over a 2 MiB/s link, both read zero for 31 seconds while the change was not on the server. The trials below did not include such a file. Do not use the rule or `loop-v2.sh` where files may be edited in place. We are testing a safer rule and will update this page.

A signal is **early** when it says done while a file on the server is still missing or wrong.

| Signal | Delay 5 s, full run | Delay 5 s, repeat run | Delay 0, full run | Delay 0, repeat run |
|---|---|---|---|---|
| Both counters zero for 10 seconds | early in **0 of 480** | **0 of 96** | 320 of 440 | 64 of 88 |
| Both counters zero, one reading | 110 of 480 | 23 of 96 | 440 of 440 | 88 of 88 |
| The writing program finished | 480 of 480 | 96 of 96 | 440 of 440 | 88 of 88 |

- The delay is `--vfs-write-back`. Its default is 5 seconds.
- One reading of zero is not enough. Right after the last close, rclone has not queued the file yet.
- With the delay at 0, every signal we tested was early in some trials. Trust none of them there.
- The full run had 1,855 trials on 4 machines. The repeat run had 779 on 4 new machines with a new seed. All the claims we wrote down for the repeat run were confirmed.

The wait loop we tested is [`rerun/wait-loop/loop-v2.sh`](rerun/wait-loop/loop-v2.sh). It needs bash, curl, jq and rclone started with `--rc`.

## If rclone was stopped too early

Copy its cache folder, both `vfs` and `vfsMeta`, before you start rclone again, because a restart can change what is in it.

- At the default delay, every missing file arrived after the restart in this test: 144 of 144 trials, then 225 of 225. That is a count, not a promise.
- At delay 0 that was not so. The repeat run added 32 trials that rewrote a file and stopped rclone by force right after the last close. In 24 of them the server was left with the version before the last save.

## What this does not show

One rclone version, on Linux, against rclone's own WebDAV server on the same machine, with cache modes `writes` and `full`. Closed files only. Nothing here is about cloud storage providers, Windows, macOS, power loss or files a program still holds open. Never early in 480 and then 96 trials is a count, not a promise.

## What is here

| Path | What it is |
|---|---|
| [`plan.md`](plan.md) | The plan, a public copy. The edits are listed at its top. Files it names that are not in this repository are our working files. |
| [`trials.csv`](trials.csv) | Full run: one line for each trial and signal |
| [`trials-repeat.csv`](trials-repeat.csv) | Repeat run: the same |
| [`rerun/`](rerun) | The scripts, trial lists and scoring, unpacked so you can read them here |
| `rclone-upload-signals-rerun.tar.gz` | The same files as `rerun/`, in one archive |
| `SHA256SUMS` | Checksums of the plan, both data files and the archive |

## Run it yourself

You need an Ubuntu 24.04 x86_64 machine with root access that you can give to the test. The commands are in [`rerun/README.md`](rerun/README.md). One block is 53 trials. Exact counts differ from machine to machine. The result to look for is that the 10 second hold stays at zero at the default delay.

Found a mistake, or got a different result? Open an issue with your `trials.csv`.

## How it was made

AI models drafted the plan, wrote and ran the scripts, scored the runs a second time with a separate program and reviewed the result. Every number comes from the scripts' output files. No person has read the scripts line by line. The write-up lists the checks and the safeguards that were not in place.

## License

Scripts: MIT, see [`LICENSE`](LICENSE). The plan, data, trial lists and documents: [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Credit TernWall Labs.
