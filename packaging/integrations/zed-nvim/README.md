# loadcap in Neovim and Zed

Your own builds and tests, started from the editor, wait in the same queue as those of your coding agents. You need
[loadcap](https://github.com/Ibrahem-al/loadcap) on your `PATH`.

## Neovim (0.10 or newer)

For one command nothing has to be installed: `:split | terminal loadcap run -- npm test`.

For the rest copy [`loadcap.lua`](loadcap.lua) to `~/.config/nvim/lua/loadcap.lua`.

**The queue in the status line**, such as `loadcap 2 running, 1 waiting (this project: 1st) · 16/18 cores · 24/56 GB`. It is empty while nothing runs
or waits, and also when loadcap isn't found. It looks every 5 seconds without holding up the editor.

```lua
vim.o.statusline = "%f %m%=%{v:lua.require'loadcap'.line()}  %l:%c"
-- or with lualine:
-- sections = { lualine_x = { require("loadcap").line } }
```

**[overseer.nvim](https://github.com/stevearc/overseer.nvim)**: every task whose command contains `test` or `build` goes into the queue.

```lua
require("overseer").add_template_hook(nil, function(task)
  local line = type(task.cmd) == "table" and table.concat(task.cmd, " ") or task.cmd or ""
  if line:find("test") or line:find("build") then task.cmd = require("loadcap").run(task.cmd) end
end)
```

Leave out what never ends, such as `npm run dev` or a watcher: it would keep its place for as long as it runs. Stopping a task in overseer
also takes it out of the queue.

**[vim-test](https://github.com/vim-test/vim-test)**: all its commands. Use a strategy that runs in the background, such as `neovim`.

```lua
vim.g["test#custom_transformations"] = { loadcap = require("loadcap").run }
vim.g["test#transformation"] = "loadcap"
```

**Not for `makeprg`:** `:make` stops the editor until the command ends, and with loadcap also while it waits.

Tried with Neovim 0.13.0 on macOS (the status line also with 0.10.4), and overseer.nvim (needs 0.11) and vim-test of 29 December 2026. Not tried: lualine, Windows.

## Zed

Zed's tasks are commands in its terminal, so `loadcap` goes in front. [`tasks.json`](tasks.json) has three examples: copy what you need into
`~/.config/zed/tasks.json` (`zed: open tasks`) or the project's `.zed/tasks.json`.

- The two with `rust-test` and `rust-mod-test` in `tags` take the place of Zed's own at the run button beside a Rust test. They are Zed's commands
  with `loadcap run --` in front.
- For another language, copy its task, put `loadcap run --` in front and keep the tag.

A queued task says in its terminal tab what it waits for. For the coding agents inside Zed see
[loadcap with Zed's agents](../../../docs/works-with.md#zed).

Not tried in Zed itself. The names were compared with the source of Zed 1.33.0, and both Rust commands ran in a shell with the values filled in.
Zed has no place for an extension to show the queue.
