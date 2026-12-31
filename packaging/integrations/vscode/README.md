# loadcap for VS Code

When several coding agents build and test on one computer, [loadcap](https://github.com/Ibrahem-al/loadcap) lets them take turns.
This extension shows that queue in the status bar: what runs, what waits and why. You can pause and resume jobs there.

**It needs loadcap 0.6.0 or newer**, a free program of its own that runs on your computer. Without it the status bar only says `loadcap off`.

![The status bar says: loadcap 1 running, 2 waiting (this project: no. 1). The menu lists the three jobs. The first in the queue is waiting for CPU cores.](https://raw.githubusercontent.com/Ibrahem-al/loadcap/main/packaging/integrations/vscode/queue.png)

The jobs in the picture are examples.

- **"this project"** is there when a waiting job was started in a folder that is open in this window, or below it. A worktree
  elsewhere doesn't count.
- **Point at it** for the cores and memory that the jobs that have started asked for; a paused one keeps them.
- **Click it** for the jobs, their place in the queue and what the next one waits for. The button at the right of a job pauses or
  resumes it. Below them: the dashboard, where the limits are, and pause or resume for all jobs.

The four commands are in the command palette under `loadcap`.

## Install

1. Install loadcap. On macOS: `brew install ibrahem-al/tap/loadcap`. [Linux, Windows and other ways](https://github.com/Ibrahem-al/loadcap#install).
2. Start it in a terminal with `loadcap start`. The extension doesn't start it.
3. Install the extension. If you read this in the editor's Extensions view, press **Install**. Otherwise, with Node.js 22 or newer,
   in the folder [`packaging/integrations/vscode`](https://github.com/Ibrahem-al/loadcap/tree/main/packaging/integrations/vscode) of the repository:

   ```bash
   npx @vscode/vsce package
   code --install-extension loadcap-0.1.0.vsix
   ```

   Without the `code` command: `Extensions: Install from VSIX...` in the command palette.

4. Try it: `loadcap run -- sleep 20` in the editor's terminal (on Windows `loadcap run -- ping -n 20 127.0.0.1`). The status bar says
   `loadcap 1 running`. Only commands started through loadcap are shown; [your agents can do that by themselves](https://github.com/Ibrahem-al/loadcap#how-agents-use-it).

## Good to know

- **Another port than 7777:** set `loadcap.port`.
- **Privacy:** it asks loadcap on `127.0.0.1` every 5 seconds, every 30 while you use another window, and nobody else. No telemetry.
- **Remote-SSH, WSL, dev containers:** it runs there and shows the loadcap of that machine. If your own computer runs one on the same
  port, "Open dashboard" can't reach the other.
- **Tried** on a Mac with the server versions of VS Code 1.151 and VSCodium 1.143, in a browser. Not yet in the desktop app, on Windows
  or on Linux. [Tell us how it went](https://github.com/Ibrahem-al/loadcap/issues/6).

To change it: `extension.js` is all of it, without a build step. `node --test test.js` tests it, and F5 in VS Code tries it.
