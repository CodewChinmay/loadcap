// node --test test.js      No VS Code and no loadcap needed: both are made up here.
const assert = require('node:assert')
const fs = require('node:fs')
const http = require('node:http')
const Module = require('node:module')
const os = require('node:os')
const path = require('node:path')
const test = require('node:test')

const seen = { commands: {}, said: [], opened: [], pick: null, port: 0 }
const item = { show() {} }
const nothing = { dispose() {} }
const vscode = {
  StatusBarAlignment: { Left: 1 }, QuickPickItemKind: { Separator: -1 }, ThemeIcon: class { constructor(id) { this.id = id } },
  Uri: { parse: (s) => s },
  env: { openExternal: async (uri) => { seen.opened.push(uri) } },
  commands: { registerCommand: (name, does) => { seen.commands[name] = does; return nothing } },
  workspace: { workspaceFolders: undefined, getConfiguration: () => ({ get: () => seen.port }), onDidChangeConfiguration: () => nothing },
  window: {
    state: { focused: true }, onDidChangeWindowState: () => nothing, createStatusBarItem: () => item,
    showInformationMessage: (m) => { seen.said.push(m) }, showWarningMessage: (m) => { seen.said.push(m) },
    createQuickPick() {
      const on = {}, set = (name) => (does) => { on[name] = does }
      seen.pick = { selectedItems: [], on, onDidTriggerItemButton: set('button'), onDidAccept: set('accept'), onDidHide: set('hide'),
        show() { seen.shown() }, hide() { on.hide() }, dispose() {} }
      return seen.pick
    },
  },
}
const load = Module._load
Module._load = (name, ...rest) => name === 'vscode' ? vscode : load(name, ...rest)
const { activate, words, jobs } = require('./extension.js')

const IDLE = { running: 0, paused: 0, waiting: [], cores: [0, 18], ram_gb: [0, 56] }
const STATE = {
  queue: [{ job_id: 'j_1', position: 2, reason: 'waiting' }, { job_id: 'j_2', position: 1, reason: 'waiting for CPU cores' },
    { job_id: null, backend: 'mac', session_name: 'a script', position: 3, reason: 'waiting for its turn' }],
  jobs: [{ id: 'j_1', label: 'late', backend: 'mac', state: 'running', desired: 'running' },
    { id: 'j_2', label: 'next', backend: 'mac', state: 'running', desired: 'running' },
    { id: 'j_3', label: 'build', backend: 'mac', state: 'running', desired: 'running' },
    { id: 'j_4', label: 'held', backend: 'mac', state: 'paused', desired: 'paused' },
    { id: 'j_5', label: 'over', backend: 'mac', state: 'finished', desired: 'running' },
    { id: 'j_7', label: 'ended', backend: 'mac', state: 'paused', desired: 'paused', exited: 1 },
    { id: 'j_8', label: 'lost', backend: 'mac', state: 'needs_relaunch', desired: 'running' },
    { id: 'j_6', label: 'cloud', backend: 'colab', state: 'running', desired: 'running' }],
}

test('the words, and whether this project waits', () => {
  const top = fs.mkdtempSync(path.join(os.tmpdir(), 'loadcap-vscode-'))
  for (const d of ['shop/web', 'shop-2', '..shop']) fs.mkdirSync(path.join(top, d), { recursive: true })
  const at = (position, d) => ({ position, cwd: d && path.join(top, d) })
  const say = (waiting, ...open) => words({ ...IDLE, waiting }, open.map((d) => path.join(top, d)))
  assert.equal(words(IDLE, []), 'loadcap idle')
  assert.equal(words({ ...IDLE, running: 2, paused: 1 }, []), 'loadcap 2 running, 1 paused')
  assert.equal(say([at(3, 'shop'), at(2, 'shop/web'), at(1, 'shop-2')], 'shop'), 'loadcap 3 waiting (this project: no. 2)')
  assert.equal(say([at(1, 'shop-2'), at(null, null)], 'shop'), 'loadcap 2 waiting')
  assert.equal(say([at(1, '..shop')], '.'), 'loadcap 1 waiting (this project: no. 1)')
  assert.equal(say([at(1, 'gone')], 'shop', 'gone'), 'loadcap 1 waiting (this project: no. 1)')
  fs.rmSync(top, { recursive: true })
})

test('the menu has this computer\'s jobs: those that run first, then the queue in its order', () => {
  assert.deepEqual(jobs(STATE).map((j) => [j.label, j.description, j.detail, j.route]), [
    ['$(play) build', 'running', undefined, '/jobs/j_3/pause'],
    ['$(debug-pause) held', 'paused', undefined, '/jobs/j_4/resume'],
    ['$(debug-stop) ended', 'stopped', undefined, '/jobs/j_7/resume'],
    ['$(debug-stop) lost', 'stopped', undefined, '/jobs/j_8/resume'],
    ['$(clock) next', 'no. 1 in the queue', 'waiting for CPU cores', '/jobs/j_2/pause'],
    ['$(clock) late', 'no. 2 in the queue', undefined, '/jobs/j_1/pause'],
    ['$(clock) a script', 'no. 3 in the queue', 'waiting for its turn', undefined]])
})

test('from a click to loadcap and back', async () => {
  const asked = []
  const answers = { 'GET /line': [200, { ...IDLE, running: 1 }], 'GET /state': [200, STATE],
    'POST /pause-all': [200, { ok: true, jobs: 1, direct: 2 }], 'POST /jobs/j_4/resume': [409, { error: 'the job has finished' }] }
  const server = http.createServer((req, res) => {
    asked.push(`${req.method} ${req.url}`)
    assert.equal(req.headers.origin, undefined)
    const [status, doc] = answers[`${req.method} ${req.url}`]
    res.writeHead(status).end(typeof doc === 'string' ? doc : JSON.stringify(doc))
  })
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve))
  seen.port = server.address().port
  const context = { subscriptions: [] }
  const run = (name) => seen.commands[`loadcap.${name}`]()
  const open = async () => {
    const shown = new Promise((resolve) => { seen.shown = resolve })
    const over = run('menu')
    await shown
    await new Promise(setImmediate)
    return [seen.pick, over]
  }
  try {
    await activate(context)
    assert.equal(item.text, 'loadcap 1 running')
    assert.deepEqual(asked, ['GET /line'])
    await run('pauseAll')
    assert.equal(seen.said.pop(), 'loadcap: 1 job paused. 2 running without the queue go on.')
    await run('dashboard')
    assert.deepEqual(seen.opened, [`http://127.0.0.1:${seen.port}/`])

    let [pick, over] = await open()             // the button: the error of loadcap reaches the user
    pick.on.button({ item: pick.items.find((i) => i.label.endsWith('held')) })
    await over
    assert.equal(seen.said.pop(), 'loadcap: the job has finished')
    ;[pick, over] = await open()                // Enter on a job changes nothing and leaves the menu open
    asked.length = 0
    pick.selectedItems = [pick.items[0]]
    pick.on.accept()
    pick.hide()
    await over
    assert.deepEqual(asked.filter((a) => a.startsWith('POST')), [])

    const says = async (status, doc) => {
      answers['GET /line'] = [status, doc]
      for (const s of context.subscriptions) s.dispose && s.dispose()
      context.subscriptions = []
      await activate(context)
      return item.text
    }
    assert.equal(await says(404, { detail: 'Not Found' }), 'loadcap needs a restart')
    assert.equal(await says(200, '<html>'), "loadcap doesn't answer")
    assert.equal(await says(200, { hello: 1 }), "loadcap doesn't answer")
    server.close()
    server.closeAllConnections()
    assert.equal(await says(200, IDLE), 'loadcap off')
    await run('menu')
    assert.equal(seen.said.pop(), 'loadcap is off. Start it in a terminal: loadcap start')
  } finally {
    for (const s of context.subscriptions) s.dispose && s.dispose()
    server.close()
  }
})
