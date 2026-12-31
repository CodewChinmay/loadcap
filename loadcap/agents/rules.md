## Heavy commands go through loadcap

Several agents and long jobs share this computer. loadcap (`http://127.0.0.1:7777`) lets a heavy command wait until it
fits, so that the computer doesn't run out of memory.

- Put `loadcap run --` in front of each command that probably needs more than 2 CPU cores, 2 GB of RAM, a GPU or a minute:
  builds, `tsc`, test suites (`vitest`, `jest` and `pytest` too), browser tests, renders, `ffmpeg`, data processing, training.
  ```bash
  cd web && loadcap run -- npm run build
  ```
  loadcap learns what a command needs. For the first run of something unusual give your guess with `--approx-ram <gb>`. `--cpu` and
  `--ram` are fixed: use them only for numbers that the user gave you. `--gpu` for a GPU.
- Not for servers and watchers, which would keep their place for ever, nor for what changes something elsewhere (deploys,
  `terraform apply`, database migrations).
- A time limit goes behind it, or the waiting counts too: `loadcap run -- timeout 300 <command>`
  (not in PowerShell and cmd, whose `timeout` only waits).
- While it is queued, the command hasn't started. Leave it running and wait: don't start it again, or without loadcap. Behind
  `| tail` you see nothing of the waiting; `loadcap status` does show it.
- If the command never ran or was stopped, the last lines say why and what to do. After "gave up after waiting"
  (exit code 75, but 1 in PowerShell) run the same command from the same folder again: it keeps its place in the queue.
- `loadcap pause|resume|stop|cancel <job_id>` is for your own jobs; for any other, only when the user asks.
- If the user wants less load or noise: `loadcap cap 30 --jobs-only` (percent of the CPU for all jobs together), `loadcap cap off`,
  `loadcap fan quiet|full` (not on Windows). Don't write your own throttling script.
- Pass these rules on to subagents that may run such commands.
- If the `loadcap` command is missing, run the command without it.
