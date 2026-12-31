# loadcap in the menu bar (macOS)

One file for [SwiftBar](https://github.com/swiftbar/SwiftBar) or [xbar](https://github.com/matryer/xbar). `▶ 2 +1` means: two jobs run, one waits. `‖ 1` is a paused one.
The menu lists the jobs and why each one waits, and can

- pause, resume or end a job, or give a waiting one priority
- pause all jobs. New ones can still start
- let all jobs together use 25%, 50% or 75% of the computer, or remove that limit. This replaces the limits you have set for cores, memory
  and CPU use; a notification shows the command that brings them back

**It needs** loadcap 0.6.0 or newer and `jq`, which macOS has since version 15 (before: `brew install jq`).

**Install:** put [`loadcap.10s.sh`](loadcap.10s.sh) into the plugin folder of SwiftBar or xbar and make it executable:

```bash
chmod +x loadcap.10s.sh
```

`10s` in the name is how often it looks; SwiftBar also looks when you open the menu. Without jobs that is one small request to loadcap on
this computer. Nothing is sent anywhere else.

**Another port:** set `LOADCAP_PORT` in the plugin's settings in xbar or SwiftBar (2.1 or newer).

The output and the clicks have been tried by running the script with loadcap, and xbar's own parser reads the menu, but it has **not yet run
inside SwiftBar or xbar**.
