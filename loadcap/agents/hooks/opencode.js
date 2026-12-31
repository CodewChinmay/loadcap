// loadcap for opencode 1 and 2: heavy commands wait for their turn. Save as ~/.config/opencode/plugins/loadcap.js
// https://github.com/Ibrahem-al/loadcap/blob/main/docs/works-with.md#opencode
import { spawn } from "node:child_process"
import { accessSync, constants, existsSync, realpathSync } from "node:fs"
import { tmpdir } from "node:os"
import path from "node:path"

@QUEUED rules@

// The agent may name a folder like "packages/web". It counts from the project; opencode's server may run anywhere else.
const folder = (project, cwd) => path.resolve(project, (cwd ?? "").replace(/^~(?=\/|$)/, process.env.HOME))

export default {
  id: "loadcap",
  // opencode 2
  async setup(ctx) {
    await ctx.shell.hook("create.before", async (event) => {
      let rules
      try {
        const agents = await ctx.agent.list()
        rules = (agents.data ?? agents).flatMap((a) => a.permissions.filter((r) => names(r.action, "shell")).map((r) => r.resource))
      } catch {
        return
      }
      event.command = await queued(event.command, folder(ctx.location.directory, event.cwd), rules)
    })
  },
  // opencode 1
  async server({ client, directory }) {
    return {
      "tool.execute.before": async (input, output) => {
        if (input.tool !== "bash") return
        const { data } = await client.config.get().catch(() => ({}))
        if (!data) return
        const rules = [data, ...Object.values(data.agent ?? {})].flatMap((c) => patterns(c?.permission))
        output.args.command = await queued(output.args.command, folder(directory, output.args.workdir), rules)
      },
    }
  },
}
