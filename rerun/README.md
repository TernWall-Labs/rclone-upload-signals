# rclone upload signals: rerun kit

TernWall Labs, 2026-12-16. The write-up is at https://ternwall.com/research/rclone-upload-signals

This archive holds what you need to run the experiment again on your own Linux machine and score it.
No boat.dev account is needed. The plan, `plan.md`, and both runs' results, `trials.csv` and
`trials-repeat.csv`, are separate downloads on the same page.

The research page says how these steps went when we ran them from this archive alone on a clean
machine. Our own runs used boat.dev sandboxes, where the bundle sat at `/home/user/twr/bundle`.

## What is in it

| Path | What it is |
|---|---|
| `sandbox/` | The script bundle released for the repeat run, byte for byte, with its `BUNDLE.sha256`. Runs the trials and writes the raw records. Decides nothing about results. |
| `sandbox-full-run/` | The bundle released for the full run. It differs from `sandbox/` only in `design.py` and `install.sh`. |
| `analysis/score.py` | Scores one trial folder. |
| `analysis/analyse.py` | Scores every trial under a folder and writes `trials.csv` and the tables. |
| `analysis/false_quiet.py` | Measures the false "all done" right after the last close (claim 8 of the plan). |
| `analysis/check_claims.py` | Checks claims 1 to 7 of the repeat run against `trials.csv`. Claim 8 is `false_quiet.py`. |
| `designs/full-run/` | The trial lists of the full run, one per machine, and their `design.sha256`. |
| `designs/repeat-run/` | The trial lists of the repeat run, one per machine, and their `design.sha256`. |
| `INTERFACE.md` | The contract between the scripts: every file and field they write. A public copy: see below. |
| `wait-loop/` | The test of the wait loop on the page: the loop as tested (`loop-v2.sh`), the test's plan (a public copy), its harness (`sandbox/`, every loop variant in `loop/`, `tools/make_design.py`, the trial list `evidence/design.jsonl` and the harness's `evidence/BUNDLE-w01.sha256`), `score.py` and `extra.py`, the scored trials (`per-trial.jsonl`) and their output (`results.txt`, `extra.txt`). |
| `LICENSE` | The MIT license of the scripts. |
| `SHA256SUMS` | The SHA-256 of every other file in this archive. |

The scripts on the machine that launched and collected the runs (`pc/`) are not included. They only
created the sandboxes, copied the bundle in and copied the results back. The script that built the
repeat run's trial lists was one of them, so those lists are included as files.

`INTERFACE.md` is the contract as the scripts were built to it, with one kind of change: words about
the operator's PC and the sandbox account's hours were replaced by neutral words. No rule about a
trial, a file or a score was changed.

## License

The scripts (`sandbox/`, `sandbox-full-run/`, `analysis/` and the `.sh` and `.py` files in `wait-loop/`) are
under the MIT license in `LICENSE`.
The trial lists in `designs/`, this README, `INTERFACE.md`, the plan, the data (`trials.csv` and
`trials-repeat.csv`) and the tables are under Creative Commons Attribution 4.0 International
(CC BY 4.0), https://creativecommons.org/licenses/by/4.0/. Credit TernWall Labs.

## What you need

- Ubuntu 24.04 on x86_64, with root access, internet access for the setup, and `/dev/fuse`.
- Free disk. The runner stops before a trial when the root disk is more than 80 percent full.
- A machine you can give to the test while it runs. The runner starts and stops network namespaces,
  virtual links, `tc netem` rules on those links and FUSE mounts for every trial. Besides the packages
  below, `install.sh` writes `/usr/local/bin/rclone`, `/etc/twr-runner.env` and the service
  `twr-runner.service`. Trials work in `/var/tmp/twr` and the root folder you give.

`install.sh` installs the Ubuntu packages it needs (`fuse3`, `iproute2`, `util-linux`, `procps`,
`psmisc`, `kmod`, `unzip`, `curl`, `ca-certificates`, `python3`) and rclone v1.76.1 from
https://downloads.rclone.org/v1.76.1/ after checking the zip against rclone's published SHA256SUMS.

## Run one block

One block is 48 Part A trials, one of every combination, plus the five controls. This runs block 1
of our full run's first machine, with the same trial IDs and seeds. The runner takes whole blocks
only: it refuses a list cut short, such as part of a block.

```sh
tar xzf rclone-upload-signals-rerun.tar.gz
cd rclone-upload-signals-rerun
sha256sum -c SHA256SUMS

# The trial list: block 1 of run f01 (53 trials).
grep '"block": 1,' designs/full-run/design-f01.jsonl > design.jsonl

# The bundle and the trial list in place. Any root folder works. This uses /opt/twr.
sudo mkdir -p /opt/twr/results/f01
sudo cp -r sandbox /opt/twr/bundle
sudo cp design.jsonl /opt/twr/results/f01/design.jsonl

# Install rclone and start the runner as the service twr-runner.
sudo bash /opt/twr/bundle/install.sh --run f01 --root /opt/twr
```

The runner works through the list by itself and carries on after a reboot. It is finished when
`/opt/twr/results/f01/DONE` exists. Watch it with:

```sh
systemctl status twr-runner.service
sudo tail -n 5 /opt/twr/results/f01/runner.jsonl
```

To make a fresh list instead, with your own seed, use `design.py`. This makes one Part A block for run `f01`:

```sh
python3 sandbox/design.py --stage f --sandboxes 1 --seed 12345 --blocks-a 1 --blocks-b 0 --out my-design
sudo cp my-design/design-f01.jsonl /opt/twr/results/f01/design.jsonl
```

Use `--blocks-a 0 --blocks-b 1` for a Part B block, where rclone is stopped the moment one signal
says done. The full run's lists came from this command, and it gives the same bytes again:

```sh
python3 sandbox-full-run/design.py --stage f --sandboxes 4 --seed 20261216 --blocks-a 20 --blocks-b 15 --out full-run-design
```

One machine runs one run ID. To run a second block on the same machine, use a new run ID, such as
`f02`, with its own results folder.

## Score it

`analysis/` needs only Python 3.11 or newer and reads nothing but the records. It can run on any machine.
`false_quiet.py` and `check_claims.py` take the records folder and the folder `analyse.py` wrote.

```sh
sudo python3 analysis/analyse.py /opt/twr/results --out my-tables
```

It writes `trials.csv` (one line for each trial and signal), the tables as CSV files, `tables.md`
and `summary.json`. To score one trial on its own:

```sh
sudo python3 analysis/score.py /opt/twr/results/f01/trials/twr-f01-b01-a006
```

## Checked against our own records

We scored our full run again with the scripts in this archive. trials.csv and every table came out
byte for byte the same. Only `runs.csv` differed, in the folder path it records.

## The wait loop

`wait-loop/loop-v2.sh` is the loop on the page, byte for byte. It was run in the same setup as the
main runs. The harness is here as it ran, so you can see exactly how: `sandbox/`, the loop variants
in `loop/`, `tools/make_design.py` and the trial list `evidence/design.jsonl`. Every file in
`sandbox/` and `loop/` matches its line in `evidence/BUNDLE-w01.sha256`, the list the harness ran from.

The scored outcome of each trial is here (`per-trial.jsonl`, `results.txt`, `extra.txt`). The raw
records are not, so you cannot score the test again from this archive alone. The harness has not
been run from this archive. `score.py` reads the raw records:

```sh
python3 wait-loop/score.py <results dir> <out results.txt> [<out per-trial.jsonl>]
```

## What counts as the same result

From the plan: a signal that we saw early must be seen early again at least once in the same group
of a fresh block. A signal we never saw early, the 10 second hold at a write back delay of 5 seconds,
must stay at zero. Exact counts differ from machine to machine, because a timing race depends on the
machine's speed. Compare your `trials.csv` with ours by write back delay, workload and signal.
