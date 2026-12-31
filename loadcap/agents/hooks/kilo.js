// loadcap for Kilo Code: heavy commands wait for their turn. Save as ~/.config/kilo/plugins/loadcap.js
// https://github.com/Ibrahem-al/loadcap/blob/main/docs/works-with.md#kilo-code
import { spawn } from "node:child_process"
import { accessSync, constants, existsSync, realpathSync } from "node:fs"
import { tmpdir } from "node:os"
import { resolve as absolute } from "node:path"

@QUEUED rules, defaults@

// Kilo's own rules (they allow `tsc`, for example) count until one of yours is about every command.
const forEvery = (p) => typeof p === "string" || typeof p?.bash === "string" || p?.["*"] !== undefined || p?.bash?.["*"] !== undefined

export default {
  id: "loadcap",
  async server({ client, directory }) {
    return {
      "tool.execute.before": async (input, output) => {
        const args = output.args
        // (background_process has a command when it starts one: Kilo tells its models to use it for builds and tests)
        if (!["bash", "background_process"].includes(input.tool) || typeof args.command !== "string") return
        const { data } = await client.config.get().catch(() => ({}))
        if (!data) return
        const owners = [data, ...Object.values(data.agent ?? {}), ...Object.values(data.mode ?? {})]
        const rules = owners.flatMap((c) => patterns(c?.permission))
        args.command = await queued(args.command, absolute(directory, args.workdir ?? ""), rules, !forEvery(data.permission))
      },
    }
  },
}
