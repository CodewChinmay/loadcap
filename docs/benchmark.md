# Benchmark: more jobs than the memory can hold

loadcap exists for one case: several heavy jobs that together need more memory than the machine has. This page
measures that case. The same jobs are started all at once, and then through `loadcap run`.
One run told second by second, with what to do about it: [Four agents build at once](https://ibrahem-al.github.io/loadcap/four-agents-build-at-once/).

**In short**, on a 4-core machine with 16 GB of RAM:

- **All at once, 21 of 88 jobs were killed** by the kernel because memory ran out. Through loadcap, none of 88
  were, with or without declared sizes.
- **VS Code type-checks finished much sooner through loadcap:** a median of 120 s instead of 219 s until all four
  had succeeded, counting the restarts of the killed ones.
- **Grafana builds finished slightly sooner:** 175 s instead of 191 s. With no sizes given it was 155 s. If you
  only count until the first batch is over, with one or two builds dead, all at once was faster than loadcap with
  declared sizes (156 s against 175 s).
- **The synthetic jobs usually finished later through loadcap** (66 s against 47 s, and 71 s against 62 s).
- **On a Mac with 7 GB** it is slowness, not kills: macOS killed no job, but started all at once, four Excalidraw
  builds were not done after 5 minutes in any of four runs. Through loadcap they took 141-191 s.
  [Details and limits](#on-a-mac).
- The benchmark also **found a loadcap bug** that could leave a queue waiting forever. It is fixed, and the results
  from before the fix are [below](#before-the-fix).

![Seconds until every job of the batch had succeeded, one mark per run](assets/benchmark-oversubscribed.svg)

## Results

Four runs of everything, each on its own fresh machine, measured on 2026-12-26 at commit `7269cdf`
([workflow run](https://github.com/Ibrahem-al/loadcap/actions/runs/51871855708), [raw results](../bench/results/oversubscribed-20261226)). Times are the median,
with the fastest and slowest run in brackets. That commit is 0.1.0 plus later changes and the guard fix
[below](#before-the-fix); 0.2.0 itself was not measured.

| Workload | How | Runs | Jobs that failed the first time | Killed by the OOM killer | First batch over after | Every job had succeeded after | Peak swap (GB) | Major page faults | Memory stall, full (s) |
|---|---|---|---|---|---|---|---|---|---|
| Grafana production build | All at once | 4 | 5 of 24 | 5 | 156 (140-192) s | 191 (170-228) s | 3.0 | 79509 (65680-114773) | 6 (4-7) |
| Grafana production build | loadcap, sizes declared | 4 | 0 of 24 | 0 | 175 (155-221) s | 175 (155-221) s | 0.0 | 3624 (3439-3995) | 0 |
| Grafana production build | loadcap, no sizes given | 4 | 0 of 24 | 0 | 155 (131-194) s | 155 (131-194) s | 0.0 | 3811 (3626-4287) | 0 |
| VS Code type-check | All at once | 4 | 8 of 16 | 8 | 154 (139-194) s | 219 (193-254) s | 3.0 | 951925 (721191-1066668) | 14 (10-38) |
| VS Code type-check | loadcap, sizes declared | 4 | 0 of 16 | 0 | 120 (114-161) s | 120 (114-161) s | 0.0 | 1638 (1496-1806) | 0 |
| VS Code type-check | loadcap, no sizes given | 4 | 0 of 16 | 0 | 124 (122-161) s | 124 (122-161) s | 0.6 (0.3-1.3) | 18382 (9731-98037) | 1 (0-2) |
| Synthetic, just over the RAM | All at once | 4 | 0 of 24 | 0 | 47 (37-111) s | 47 (37-111) s | 2.9 (2.3-3.0) | 1060498 (432171-3371347) | 10 (7-73) |
| Synthetic, just over the RAM | loadcap, sizes declared | 4 | 0 of 24 | 0 | 66 (65-66) s | 66 (65-66) s | 0.0 | 442 (382-450) | 0 |
| Synthetic, just over the RAM | loadcap, no sizes given | 4 | 0 of 24 | 0 | 66 (66-67) s | 66 (66-67) s | 0.0 | 294 (108-546) | 0 |
| Synthetic, far over the RAM | All at once | 4 | 8 of 24 | 8 | 39 (33-52) s | 62 (56-74) s | 3.0 (2.8-3.0) | 587434 (204383-1440883) | 12 (6-12) |
| Synthetic, far over the RAM | loadcap, sizes declared | 4 | 0 of 24 | 0 | 71 s | 71 s | 0.0 | 88 (52-173) | 0 |
| Synthetic, far over the RAM | loadcap, no sizes given | 4 | 0 of 24 | 0 | 71 (70-71) s | 71 (70-71) s | 0.0 | 192 (101-497) | 0 |

- **Failed the first time**: the job's exit code was not 0. Every one of these was an out-of-memory kill.
- **Every job had succeeded after**: the failed jobs were started again, together and in the same way, until all
  had succeeded.
- **Memory stall, full**: how long every task that wanted to run was waiting for memory (Linux PSI).

## What this shows, and what it does not

- With declared sizes, loadcap ran **one real build at a time**, because two did not fit: two VS Code type-checks
  need more memory than there is, and two Grafana builds that declare 3 cores each need more than 4 cores. A plain
  "one after another" loop should therefore take about as long. What loadcap adds is that nobody has to
  know that, or coordinate it between separate agents.
- Declaring sizes was **not always faster**. For Grafana the default of 2 cores and 2 GB let two builds run at once,
  and that was the fastest way in all four runs.
- **Without sizes, loadcap can still run out of memory.** Two VS Code type-checks were let in together
  as "2 GB" jobs, used 7 GB each, and the machine came down to 0.1-0.2 GB free and swapped up to 1.3 GB. In the
  four runs above every job still survived. In the runs before the fix, jobs were killed that way, on a machine whose
  swap was off. Give `--ram` for anything big.
- In each of those VS Code runs the memory guard also asked two jobs to stop, one after the other. Each finished within
  the 45 s it is given. A longer job would have been **stopped by loadcap** (SIGTERM), so it would have had to be started again.
- The synthetic jobs are a bad case for loadcap by design. Each runs for 20 s by the clock, however little CPU
  it gets, so sharing the CPU costs "all at once" nothing. They also never read their memory again, so swapping it
  out is cheap. Real builds do neither.
- It is one kind of machine, a cloud VM with little swap (3 GB). macOS behaves differently: [see below](#on-a-mac).
- Nobody was using the machine. How it feels to work on it meanwhile was not measured here.
- Four runs are few, and the CPU model differed between machines. Compare the modes within one repetition, which
  always ran on the same machine.

## Method

**Machine.** GitHub-hosted `ubuntu-26.04` runner: 4 virtual cores, 15.3 to 15.6 GB usable RAM, a 3 GB swap file,
`vm.swappiness` 60. Each repetition of each workload gets its own runner, and all modes of that repetition run on it.

**Workloads.**

| Workload | Command | Jobs | One job alone | Together | Declared to loadcap |
|---|---|---|---|---|---|
| Grafana 13.4.1 production build | `pnpm run build` | 6 | 3.7-3.9 GB, 2.1-3.0 cores, 28-49 s | about 23 GB | `--cpu 3 --ram 4.5` |
| VS Code 1.151.1 type-check | `pnpm run typecheck-client` | 4 | 7.4-7.5 GB, 3.4-3.5 cores, 27-39 s | about 30 GB | `--cpu 3 --ram 7.5` |
| Synthetic, just over the RAM | `bench/workload.py --ram-gb 2.75 --cpus 2 --seconds 20` | 6 | 2.75 GB, 2 cores, 22 s | 16.5 GB | `--cpu 2 --ram 2.75` |
| Synthetic, far over the RAM | `bench/workload.py --ram-gb 4 --cpus 2 --seconds 20` | 6 | 4 GB, 2 cores, 22 s | 24 GB | `--cpu 2 --ram 4` |

Every build has its own checkout with its own `pnpm install`, as parallel agents in separate worktrees would.
The declared size of a real build is what one build alone used: mean cores rounded to a whole core, peak RAM
rounded up to the next 0.5 GB. It was set from trial runs before the runs on this page. Grafana's build cache is off
(`NX_SKIP_NX_CACHE=true`, `NX_DAEMON=false`), so that every build really builds.

**Modes.** `solo` is one job alone, for reference. `at-once` starts all jobs together. `loadcap` starts all together
through `loadcap run --cpu C --ram R -- <command>`. `loadcap-default` does the same with plain
`loadcap run -- <command>`, which stood for 2 cores and 2 GB when this was measured (sizes are now learned from
earlier runs).

**Order.** The order changes with every repetition, after `solo`: at-once, loadcap, default / default, loadcap,
at-once / loadcap, at-once, default / default, at-once, loadcap.

**loadcap.** A fresh isolated coordinator for each run (temporary home, port 7880) with every setting at its default:
RAM headroom 15 % of the machine (2.3 GB), guard mode `growth` with 64 MB, no CPU, RAM or job caps. The full
settings and the coordinator's own event log are in each result file.

**Between runs.** The page cache is dropped, swap is emptied, and 5 s pass.

**Measured** from the kernel's counters: `/proc/meminfo` (RAM in use is total minus available) and
`/proc/pressure/memory` every 0.25 s; `/proc/vmstat` for major page faults, swapped pages and out-of-memory kills.

**Given up** after 360 s for one batch, and 480 s for one mode with its restarts (at most 3).

**Two things that differ from a normal machine**, the same in every mode:

- The jobs get the highest out-of-memory score, so that the kernel kills a job and not the CI runner's agent. On your
  machine it might pick your editor or browser instead.
- The benchmark leaves the CI agent's systemd service for a control group of its own, without limits. In
  [the first attempt](https://github.com/Ibrahem-al/loadcap/actions/runs/51866286616) it had not: six of the eight machines with real builds shut down during "all at
  once", most likely because systemd stops a whole service when one process in it is killed for memory. Those runs
  say nothing about the jobs, and are not used. (Of the other two, one reached the time limit and one left no log.)

## On a Mac

macOS does not kill a job quickly when memory runs out. It compresses memory first, then swaps. So the question is how
slow the machine gets, and whether it can still be used. Four runs of everything on GitHub's standard `macos-26` runners
(Apple M1, virtual, 3 cores, 7 GB of RAM), measured on 2026-12-26 at commit `5bbc21a`, which has the loadcap of 0.2.1
([workflow run](https://github.com/Ibrahem-al/loadcap/actions/runs/51881415515),
[raw results](../bench/results/oversubscribed-macos-20261226)).
Medians, with the lowest and highest run in brackets.

| Workload | How | Runs | Jobs not finished after the first batch | Every job had succeeded after | A tiny command took, median | ...slowest 5 % | ...worst | Memory pressure raised for | Peak compressed memory (GB held) | Decompressed (GB) | Swap growth (GB) |
|---|---|---|---|---|---|---|---|---|---|---|---|
| Excalidraw production build | One job alone | 4 | 0 of 4 | 34 (30-53) s | 34 (34-46) ms | 99 (50-130) ms | 105 (52-144) ms | 0 s | 0.9 (0.7-1.0) | 0.0 (0.0-0.1) | 0.0 |
| Excalidraw production build | All at once | 4 | 16 of 16 | not within 300 s in 4 of 4 runs | 61 (59-68) ms | 518 (408-751) ms | 1050 (836-1590) ms | 191 (171-215) s | 8.7 (8.6-8.9) | 57.8 (35.9-59.4) | 0.5 (0.4-0.6) |
| Excalidraw production build | loadcap, sizes declared | 4 | 0 of 16 | 163 (144-191) s | 39 (32-42) ms | 90 (78-95) ms | 174 (129-243) ms | 0 s | 1.5 (1.0-2.1) | 0.4 (0.1-0.8) | 0.0 |
| Excalidraw production build | loadcap, no sizes given | 4 | 0 of 16 | 161 (141-171) s | 37 (32-39) ms | 95 (79-97) ms | 142 (115-375) ms | 0 s | 1.4 (1.1-1.9) | 0.3 (0.1-0.5) | 0.0 |
| Synthetic | One job alone | 4 | 0 of 4 | 21 (19-23) s | 31 (25-34) ms | 50 (36-67) ms | 55 (36-87) ms | 0 s | 0.6 (0.4-0.8) | 0.0 | 0.0 |
| Synthetic | All at once | 4 | 10 of 20 | 263 (228-299) s; not within 300 s in 2 of 4 runs | 222 (200-239) ms | 576 (470-747) ms | 1209 (1079-1980) ms | 269 (206-277) s | 8.8 (8.6-9.4) | 167.4 (96.9-174.4) | 0.7 (0.6-0.8) |
| Synthetic | loadcap, sizes declared | 4 | 0 of 20 | 77 (50-104) s | 46 (39-68) ms | 122 (105-153) ms | 217 (108-301) ms | 0 s | 1.9 (1.2-3.2) | 0.3 (0.2-5.5) | 0.0 |
| Synthetic | loadcap, no sizes given | 4 | 0 of 20 | 103 (100-165) s | 24 (23-44) ms | 65 (43-71) ms | 163 (86-279) ms | 0 s | 1.1 (0.5-2.0) | 0.2 (0.0-0.7) | 0.0 |

- **Jobs not finished after the first batch**: every one of them was still running when the benchmark gave up on it after
  300 s. macOS killed no job, and none failed by itself.
- **A tiny command**: once a second, a shell lists a folder and reads a 1 MB file. This is how long that took.
- **Memory pressure raised**: how long macOS itself reported "warn" or "critical". It was "critical" for at most 6 s in a run.
- **Decompressed**: how much memory had to be unpacked again because a job needed it.

**What this shows**

- **All at once, the builds hardly got anywhere.** One build alone takes 30-53 s. Four at once were not done after 300 s
  in any run, although they had used more CPU time by then (888-894 core-seconds) than all four need one after
  another (382-534). The synthetic jobs were done after 228 and 299 s in two runs, and not after 300 s in the
  other two. Through loadcap they took 50-165 s.
- **In all 16 comparisons on the same machine, the jobs were done sooner through loadcap**, with and without
  declared sizes. By how much is not known where "all at once" was given up on.
- **The machine got sluggish, not unusable.** While everything ran at once, a tiny command took 1.5 to 10 times as long as
  through loadcap in the median, and 0.8 to 2 s at worst. Through loadcap the worst was 0.4 s.
- **It was the compressor, not the swap.** Swap grew by less than 1 GB, but 36-174 GB were unpacked again.

**Where loadcap does badly on a small Mac**

- **It may never start a job that would fit.** An idle runner has 3.8-5 GB of its 7 GB free, and loadcap
  keeps 1.5 GB free. Grafana's build needs 3.7 GB and runs well alone here (68 s, no memory pressure). Declared as
  `--ram 4`, it was still waiting after 75 s on an idle machine when the check ended ("would leave 0.4 GB free,
  under the 1.5 GB headroom"), and nothing was running that could have made room. The only way around it is a
  much lower `ram_headroom_gb` in the settings (0.4 here), or declaring less than the job needs. For the same reason Excalidraw's build, which needs 2.52 GB, was declared as 2.5 GB
  and not rounded up to 3 GB as on Linux: 3 GB was not let in on an idle runner either.
  With the fix in 0.4.0 ([#45](https://github.com/Ibrahem-al/loadcap/issues/45)), a job using 3.7 GB with
  `--ram 4` started after 34 seconds in both runs and finished without swap growth or intervention from the memory guard.
- **It can let in one job too many.** In three of the four runs with declared sizes, a third synthetic job of 1.5 GB was
  started after 6-8 s, although only two fit next to the headroom. loadcap reads the free memory as macOS's "free" plus
  "inactive" pages, and inactive pages can belong to a running job, which is the most likely cause: with two jobs holding 3.0 GB, the
  free memory had gone down by only 1.5-2.2 GB. In run 3 the first three jobs then took 47-52 s instead of 19 s, with more
  unpacking of memory than in the other runs, and in run 4 62-68 s instead of 23 s. All finished.
  loadcap 0.4.0 fixes the memory estimate that let a third job start
  ([#46](https://github.com/Ibrahem-al/loadcap/issues/46)). In a separate comparison that happened in 3 of 15 runs before the
  fix and 0 of 15 after.
- loadcap ran **one build at a time**. A plain "one after another" loop should take as long or slightly less: loadcap needs
  up to 3 s to start the next job.

**What it does not show**

- **Nothing about later versions.** `main` has since changed how a job without declared sizes is sized and how free memory is
  checked before a job starts.
- **Nothing about larger Macs.** 7 GB and 3 cores is less than any Mac sold today, and the jobs were chosen to need
  far more than it has. With enough memory for all jobs, loadcap has nothing to gain here.
- **"No sizes given" looks safer than it is.** The default is 2 cores, so on 3 cores only one job runs at a time,
  whatever memory it needs. A Mac with 8 or more cores would let in several, as on [Linux](#what-this-shows-and-what-it-does-not).
- **How apps feel.** There was no screen and no open browser or editor. A small command needs little memory; an app whose
  memory was compressed or swapped out would be slower to come back. That was not measured.
- The synthetic jobs read all of their memory all the time, which is the worst case for a compressor. Real programs
  leave part of theirs alone.
- Whether macOS killed any *other* process is not fully known: it stopped idle background services, and only the first 60 lines
  of that log were kept.

**How it was measured, where it differs from Linux**

| Workload | Command | Jobs | One job alone | Together | Declared to loadcap |
|---|---|---|---|---|---|
| Excalidraw 0.18.1 production build | `yarn build` | 4 | 2.5 GB, 2.6 cores, 30-53 s | about 10 GB | `--cpu 3 --ram 2.5` |
| Synthetic | `bench/workload.py --ram-gb 1.5 --fill half-random --passes 20` | 5 | 1.5 GB, 1 core, 19-23 s | 7.5 GB | `--cpu 1 --ram 1.5` |

- Sizes come from [trial runs of one job alone](../bench/results/oversubscribed-macos-20261226/trial), and were fixed before the first
  comparison. The two Linux builds were not used: VS Code's type-check needs more memory than the machine has, and Grafana's
  is not let in (above). A debug build of swift-format was tried and dropped, at 173 s and 4.2 GB for one.
- The synthetic job does a fixed amount of work here, and its memory can be compressed to about half. The Linux one is
  almost all zeros, which macOS would compress to nothing.
- One install of the project, then copied for each job (`cp -c`, separate files).
- Before each run the file cache is emptied (`purge`). Swap cannot be emptied by hand: runs after "all at once" started with
  0.2-0.5 GB of it still in use ([each run](#every-run)).
- The benchmark gives up on a batch after 300 s, and on a mode after 400 s. Jobs it had given up on were started again for the
  100 s left, all at once again, and did not finish then either.
- There is no memory stall counter (PSI) and no counter of kills on macOS. A job counts as killed if it ended by itself with an error;
  none did.

## When the jobs would have fit anyway

Then waiting only costs time. `bench/bench.py` starts N synthetic jobs (each holds some RAM and keeps some cores busy) all at once, then
the same jobs through `loadcap run` against an isolated instance, and records wall time, peak RAM in use,
peak swap growth, the highest 1-minute load average and the most jobs running at once.

Measured on an Apple M5 Pro (18 cores, 64 GB, macOS), Python 3.9, on 2026-12-13, with 6 jobs of
1.5 GB and 2 busy cores each for 20 s, and a loadcap cap of 6 cores
([raw result](../bench/results/20261213-012039.json)). The machine was not idle: other work was running in
both runs, which is why system CPU and total RAM in use are high in both.

| | All at once | Through `loadcap run` (cap 6 cores) |
|---|---|---|
| Wall time until all 6 finished | 22.8 s | 42.4 s |
| Most jobs running at once | 6 | 3 |
| Peak RAM growth over the start | 6.68 GB | 3.11 GB |
| Peak / mean system CPU (sampled every 0.5 s) | 93.4 % / 78.4 % | 62.5 % / 50.8 % |
| Highest 1-minute load average | 9.85 | 11.38 |
| Peak swap growth | 0 MB | 0 MB |
| Exit codes | all 0 | all 0 |

What this shows: loadcap trades wall time for headroom. Under the cap, half as many jobs ran at once,
the peak extra memory roughly halved, and the machine kept about a third of its CPU free, at the cost
of the batch taking about twice as long. The 1-minute load average is a slow-moving number that this
20-second test doesn't capture well (it is also affected by the other work on the machine). Neither run
swapped, because the test was deliberately kept far below the machine's RAM.

To reproduce: `python bench/bench.py --jobs 6 --ram-gb 1.5 --cpus 2 --seconds 20 --cap-cores 6`.
The script refuses to start if the jobs would need more than half of the RAM available at that moment.

## What it costs, and what taking turns changes

`bench/everyday.py` measures small things on a machine with room for all the jobs. One agent starts three builds (10 s each), and a
second later another agent starts a short test (2 s). The jobs are synthetic: one core and 0.2 GB each. Through loadcap, one job runs at a
time (`max_mac_jobs: 1`); "oldest first" is `loadcap limits --turns off`. Medians of five rounds, with the fastest and slowest in brackets:

| | The test is done after | All four are done after |
|---|---|---|
| All at once | 2.1 (2.1-2.2) s | 10.1 (10.1-10.4) s |
| loadcap, oldest first | 32.4 (32.4-32.4) s | 33.4 (33.4-33.5) s |
| loadcap, agents take turns (the default) | 21.9 (21.8-21.9) s | 33.4 (33.3-33.4) s |

- **All at once wins here,** for the test and for the whole batch. Everything fitted, so the limit only cost time.
- **With turns, the test waits for two builds instead of three:** the running one, and one more because the first agent has waited longer
  since its last start. In return, that agent's last build ends about 2 s later.
- **The more builds are queued, the more turns should help the test.** That was not measured.

What loadcap itself takes:

| | Median | Fastest and slowest |
|---|---|---|
| `true`, 30 runs | 16 ms | 5-147 ms |
| `loadcap run -- true`, nothing waiting, 30 runs | 384 ms | 177-674 ms |
| CPU time of one such `loadcap run`, without the coordinator's part | 140 ms | 120-170 ms |
| The idle coordinator, over one minute | 2 ms of CPU time per second, 61 MB of memory | one reading |

So queueing commands that take less than a few seconds isn't worth it.

Measured on 2026-12-29 on an Apple M5 Pro (18 cores, 64 GB, macOS) with Python 3.9, at commit `68e7e939`, shortly before 0.6.0
([raw result](../bench/results/everyday-20261229-210453.json)). **The computer was overloaded by other work** (load average about 65 to
130), and the benchmark ran at low priority (`nice -n 15`). An idle computer should need less time for `loadcap run -- true`. The jobs run
for a fixed time, so the first table shows who waits for whom, not how fast real builds are when they share the cores.

To reproduce, with at least 12 GB of memory available: `python bench/everyday.py` (about 9 minutes, at most four busy cores).

## Before the fix

The [first complete run](https://github.com/Ibrahem-al/loadcap/actions/runs/51869885270) used loadcap without the fix, as on `main` at `8be61c7`
([raw results](../bench/results/oversubscribed-20261226-before-guard-fix)). It found two problems:

- **A bug in loadcap.** When memory got tight, the guard could ask a job to stop that was still *waiting* for its turn.
  Such a job has no process, so it holds no memory and can never confirm. If swap had grown by more than 64 MB
  as well, the guard then stayed active on an idle machine and the queue never moved again. In one of
  the four VS Code runs two type-checks waited until they were given up on. The guard now leaves waiting jobs alone.
- **A mistake in the benchmark.** On the machines with an Intel Xeon 6975P-C, resetting the swap left it off.
  This affects the runs Grafana 2, VS Code 2 and synthetic-24gb 3 before the fix, all modes alike.

All at once, 23 of 88 jobs were killed, through loadcap with declared sizes none. With no sizes given, 4 of the 16
VS Code type-checks failed the first time: two were killed and two never started. Median times until every job had succeeded, all at once and then with
declared sizes: Grafana 228 s and 223 s, VS Code 198 s and 105 s, synthetic 48 s and 66 s (just over the RAM), 61 s and 68 s (far over it).

## Every run

The raw results of all runs are in the repository. This prints them as tables, one row for each run, for the results on top of this page, for the Mac and for
the runs before the fix:

```bash
python bench/oversubscribed_report.py bench/results/oversubscribed-20261226
python bench/oversubscribed_report.py bench/results/oversubscribed-macos-20261226
python bench/oversubscribed_report.py bench/results/oversubscribed-20261226-before-guard-fix
```

`Place` is the position in the order. `PSI some / full` are seconds in which some or all tasks waited for memory. On the Mac, "Swap before" is what an earlier
run had left, and the tiny command's times are before the jobs started, then median, slowest 5 % and worst while they ran.

## Reproduce it

**Do not run this on a machine you are using.** It makes the machine run out of memory on purpose.

On GitHub: fork the repository and start "Benchmark (oversubscribed)" from the Actions tab
([workflow](../.github/workflows/bench-oversubscribed.yml)). Choose the machine, `linux` (about 15 minutes) or `macos` (about 75, two at a time). Each job uploads its result file. On
macOS the script refuses to overload anything but a GitHub runner.

On a throwaway Linux machine with passwordless `sudo`:

```bash
pip install .
python bench/oversubscribed.py --scenario synthetic-24gb --order solo,at-once,loadcap,loadcap-default \
  --work /tmp/bench-work --yes-overload-this-machine
```

`grafana` and `vscode` need one installed checkout per job in the `--work` folder (`job0`, `job1`, ...); the workflow
shows how. The tables and the chart are made from the result files:

```bash
python bench/oversubscribed_report.py bench/results/oversubscribed-20261226 --svg docs/assets/benchmark-oversubscribed.svg
```
