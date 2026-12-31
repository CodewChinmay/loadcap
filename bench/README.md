# Benchmark

`bench.py` runs N synthetic jobs (`workload.py`: hold some RAM, keep some cores busy for a while) twice:
all started at once, then started through `loadcap run` against its own isolated coordinator (temp home,
port 7880 by default; never 7777). It records wall time, the most jobs running at once, peak RAM growth,
peak and mean system CPU, the highest 1-minute load average and peak swap growth, and writes a JSON file
with the machine's specs to `results/`.

```bash
python bench/bench.py --jobs 6 --ram-gb 1.5 --cpus 2 --seconds 20 --cap-cores 6
```

It refuses to start when the jobs would need more than half of the RAM that is free at that moment
(`--max-share` changes that, at your own risk: the "all at once" run can then push the machine into swap).
Only results that were actually measured are committed; each file says when and on what machine.

## What it costs, and what taking turns changes

`everyday.py` measures the time that `loadcap run` adds to a command, what an idle coordinator uses, and how long a short test waits
behind another agent's builds. At most four cores are busy. [Results](../docs/benchmark.md#what-it-costs-and-what-taking-turns-changes).

## More jobs than the memory can hold

`oversubscribed.py` measures the case loadcap is made for, on a throwaway Linux machine or a GitHub macOS runner only: it
runs the machine out of memory on purpose. `machine_macos.py` is what it reads on macOS. `oversubscribed_report.py` turns its result files into the tables and the chart. Results, method
and limits: [docs/benchmark.md](../docs/benchmark.md).

## A short test behind three builds

`short_test.py` measures how long a 2-second command waits when it arrives behind three 10-second ones and one may run at a time:
all at once, behind a lock file, through loadcap, and through loadcap with `--priority 1`. The jobs only sleep.

In [the result of 29 December 2026](results/short-test-20261229-214520.json) the Mac was overloaded by other work (load average 42 to 160).
Round 3 of `loadcap-priority` did not queue: `loadcap run` printed "coordinator unavailable [...] running the command directly" for all four
commands. It is kept in the file; without it the median for the test is 13.4 s instead of 12.5 s.
