-- loadcap in Neovim 0.10 or newer: the queue in the status line, and a function that puts a command in the queue.
-- Copy it to ~/.config/nvim/lua/loadcap.lua. How to use it: README.md next to this file.
local M = {}
local text, timer = "", nil

local function look()
  -- pcall: vim.system raises an error when loadcap isn't installed
  local started = pcall(vim.system, { "loadcap", "status", "--line" }, { text = true, timeout = 2000 }, function(done)
    local new = vim.trim(done.stdout or "")
    if new == "loadcap idle" or new == "loadcap off" then new = "" end      -- (off: the next job starts it)
    if new ~= text then
      text = new
      vim.schedule(function() vim.cmd.redrawstatus({ bang = true }) end)
    end
  end)
  if not started then text = "" end
end

--- The text for a status line; empty while no job runs or waits. The first call starts looking, every 5 seconds.
function M.line()
  if not timer then
    timer = vim.uv.new_timer()
    timer:start(0, 5000, vim.schedule_wrap(look))
  end
  return text
end

--- The same command, a list or a line for the shell, put in loadcap's queue.
function M.run(cmd)
  if type(cmd) == "table" then return vim.list_extend({ "loadcap", "run", "--" }, cmd) end
  -- "cd app && npm test", "CI=1 npm test": all of it belongs in the queue, which takes a shell
  if cmd:find("[;&|]") or cmd:find("^%s*[%w_]+=") then return "loadcap run -- sh -c " .. vim.fn.shellescape(cmd) end
  return "loadcap run -- " .. cmd
end

return M
