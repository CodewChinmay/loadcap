// Somebody edits package.json while "npm install ms" (or pnpm/yarn/bun add) still runs: is the edit there afterwards?
//   node js-install-lost-edit.mjs 20 npm install      node js-install-lost-edit.mjs 20 pnpm add
// The edit comes at different moments of the command; only rounds where the command was still running are counted.
// Works in a new temporary folder and deletes only that one.
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
const [rounds, ...cmd] = process.argv.slice(2)
const top = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'lost-edit-'))
const run = dir => { const p = spawn(cmd[0], [...cmd.slice(1), 'ms@2.1.3'], { cwd: dir, stdio: 'ignore' }); p.done = new Promise(r => p.on('exit', r)); return p }
const make = i => { const d = path.join(top, String(i)); fs.mkdirSync(d)
  fs.writeFileSync(d + '/package.json', JSON.stringify({ name: 'lost-edit', version: '1.0.0', private: true, dependencies: { express: '5.3.0' } }, null, 2) + '\n')
  if (cmd.join(' ').includes('yarn')) fs.writeFileSync(d + '/yarn.lock', '')
  return d }
await run(make('warm')).done
let t = Date.now(); await run(make('time')).done; const alone = Date.now() - t
let counted = 0, lost = 0, late = 0, noadd = 0
for (let i = 0; i < +rounds; i++) {
  const dir = make(i), file = dir + '/package.json', p = run(dir)
  await new Promise(r => setTimeout(r, alone * (0.1 + 0.8 * i / rounds)))
  const j = JSON.parse(fs.readFileSync(file, 'utf8') || '{}'); j.scripts = { hello: 'echo hello' }
  const wrote = !!j.dependencies.ms
  fs.writeFileSync(file, JSON.stringify(j, null, 2) + '\n')
  const code = p.exitCode === null ? await p.done : (late++, null)
  if (code === null || wrote) continue
  counted++
  const end = JSON.parse(fs.readFileSync(file, 'utf8'))
  if (!end.scripts) lost++
  if (!end.dependencies.ms) noadd++
}
console.log(`${cmd.map(c => path.basename(c)).join(' ')}: alone ${alone} ms; ${counted} rounds with the edit before the command had saved: ${lost} lost the edit, ${noadd} lost the added package`)
fs.rmSync(top, { recursive: true, force: true })
