# loadcap for GitHub Copilot

Two Copilot sessions in two worktrees both start a build. Each fits on the computer, together they don't: it swaps, or the
tests run into their time limits. With this plugin the second build waits for the first, and then starts by itself.

A hook looks at each shell command before it runs. It puts a build, a test suite or another known heavy command behind
[loadcap](https://github.com/Ibrahem-al/loadcap), a free queue on your own computer: `cargo build` becomes
`loadcap run ... -- cargo build`. The queue is shared with Claude Code, Codex and your own terminals.

## Install

macOS or Linux. The plugin does nothing without the command `loadcap`, version 0.6.0 or newer, which you install yourself:

```bash
brew install ibrahem-al/tap/loadcap                          # macOS
pipx install git+https://github.com/Ibrahem-al/loadcap       # Linux, Python 3.9 or newer
```

Then `loadcap init` starts the queue, now and at every login (`loadcap start`: only now). Add the plugin, and start Copilot again
afterwards: `loadcap` has to be on the `PATH` that Copilot was started with.

```bash
copilot plugin marketplace add Ibrahem-al/loadcap
copilot plugin install loadcap@loadcap
```

## Try it

Ask Copilot to build the project, and look at `loadcap status` in another terminal meanwhile. Start a second build in
another session: when there isn't enough room, one of them says that it is queued and what it waits for.

## What it does and doesn't do

- **Your permissions stay in force.** The hook never approves a command. Copilot checks the new command as usual, so it can ask
  again about one that you allowed. A command that one of your rules names stays as it is.
- **It only knows [well-known heavy commands](https://github.com/Ibrahem-al/loadcap/blob/main/docs/agent-integration.md#what-counts-as-heavy).**
  For others there is the skill in this plugin, which Copilot may or may not follow.
- **CPU and RAM are estimates,** learned from earlier runs. A build can use more than it asked for.
- **It doesn't make a single build faster,** and with one session at a time you won't notice it.
- **`copilot -p`** ends what is still waiting 10 minutes after its last answer. `export COPILOT_TASK_WAIT_TIMEOUT_SECONDS=7200`
  gives it two hours.
- **In Copilot's sandbox** (off by default), on Windows and in cloud sessions, the hook does nothing.
- If loadcap is missing or stopped, commands run as if the plugin weren't there.

To switch the hook off for one session, start Copilot with `LOADCAP_HOOK=0`. To remove it: `copilot plugin uninstall loadcap@loadcap`.
If you used `loadcap hook copilot --write` before, you don't need this plugin: it is the same hook.

## Privacy

No account and no telemetry. The hook reads the command that is about to run and Copilot's local permission files, and talks to
loadcap on 127.0.0.1. loadcap keeps its list of jobs in `~/.loadcap`; `loadcap uninstall --purge` deletes it.

[Questions and bugs](https://github.com/Ibrahem-al/loadcap/issues)
