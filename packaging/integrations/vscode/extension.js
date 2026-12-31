// The loadcap queue in VS Code's status bar. It asks GET /line, which is made for status bars, and GET /state only when the
// menu opens. It runs in the extension host: loadcap refuses what comes from a webview, because that has a foreign Origin.
const fs = require('fs')
const http = require('http')
const path = require('path')
const vscode = require('vscode')

const LOOK_MS = 5000            // and six times as long while the window isn't the one in use
const OFF = 'loadcap off', SILENT = "loadcap doesn't answer", OLD = 'loadcap needs a restart'

function port() {
  return vscode.workspace.getConfiguration('loadcap').get('port') || Number(process.env.LOADCAP_PORT) || 7777
}

function ask(method, route) {
  return new Promise((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port: port(), method, path: route, agent: false, timeout: 3000 }, (res) => {
      const parts = []
      res.on('data', (part) => parts.push(part))
      res.on('error', reject)
      res.on('end', () => {
        let doc
        try { doc = JSON.parse(Buffer.concat(parts).toString()) } catch { /* not loadcap, or its plain-text error */ }
        if (res.statusCode === 200 && doc) resolve(doc)
        else reject(new Error([404, 500].includes(res.statusCode) ? OLD : (doc && doc.error) || SILENT))
      })
    })
    req.on('timeout', () => req.destroy(new Error(SILENT)))
    req.on('error', (e) => reject(e.code === 'ECONNREFUSED' ? new Error(OFF) : e))
    req.end()
  })
}

function real(folder) {
  try { return fs.realpathSync(folder) } catch { return folder }
}

/** The first place in the queue of a job that was started in one of these folders, or below. */
function place(waiting, folders) {
  const tops = waiting.length ? folders.map(real) : []
  const ours = waiting.filter((w) => w.cwd && w.position && tops.some((top) => {
    const way = path.relative(top, real(w.cwd))
    return way !== '..' && !way.startsWith('..' + path.sep) && !path.isAbsolute(way)
  }))
  return ours.length ? Math.min(...ours.map((w) => w.position)) : null
}

/** What the status bar says about an answer to GET /line. */
function words(d, folders) {
  const waiting = d.waiting.length
  const counts = [[d.running, 'running'], [waiting, 'waiting'], [d.paused, 'paused']].filter(([n]) => n)
  if (!counts.length) return 'loadcap idle'
  const at = place(d.waiting, folders)
  return `loadcap ${counts.map(([n, what]) => `${n} ${what}`).join(', ')}${at ? ` (this project: no. ${at})` : ''}`
}

/** What it waits for. A bare "waiting" says no more than its place in the queue does. */
const why = (lease) => (lease && lease.reason !== 'waiting' && lease.reason) || undefined

/** The jobs on this computer for the menu, from GET /state: first those that hold cores and memory, then the queue in its order. */
function jobs(state) {
  const queue = new Map(state.queue.map((lease) => [lease.job_id, lease]))
  const rows = state.jobs.filter((j) => j.backend === 'mac' && j.state !== 'finished').map((j) => {
    const lease = queue.get(j.id)
    const stopped = j.state === 'needs_relaunch' || (j.state === 'paused' && (j.exited || j.released))    // only its entry is left
    const paused = stopped || j.desired === 'paused'
    return {
      label: `$(${stopped ? 'debug-stop' : paused ? 'debug-pause' : lease ? 'clock' : 'play'}) ${j.label}`,
      description: (stopped ? 'stopped' : lease ? `no. ${lease.position} in the queue` : j.state) +
        (j.desired === 'paused' && j.state !== 'paused' ? ', pause asked for' : ''),
      detail: why(lease),
      buttons: [{ iconPath: new vscode.ThemeIcon(paused ? 'debug-continue' : 'debug-pause'), tooltip: paused ? 'Resume' : 'Pause' }],
      route: `/jobs/${encodeURIComponent(j.id)}/${paused ? 'resume' : 'pause'}`,
      order: lease ? lease.position : 0,
    }
  })
  for (const lease of state.queue) {        // a program can wait without a job: the status bar counts it too, but it can't be paused
    if (lease.backend === 'mac' && !lease.job_id) {
      rows.push({ label: `$(clock) ${lease.session_name || 'a program'}`, description: `no. ${lease.position} in the queue`,
        detail: why(lease), order: lease.position })
    }
  }
  return rows.sort((a, b) => a.order - b.order)
}

function activate(context) {
  const item = vscode.window.createStatusBarItem('loadcap.queue', vscode.StatusBarAlignment.Left, 0)
  item.name = 'loadcap'
  item.command = 'loadcap.menu'
  let timer = null, turn = 0, over = false

  async function look() {
    const mine = ++turn
    clearTimeout(timer)
    let text, tip
    try {
      const d = await ask('GET', '/line')
      text = words(d, (vscode.workspace.workspaceFolders || []).map((f) => f.uri.fsPath))
      tip = `Asked for by jobs that have started: ${d.cores[0]} of ${d.cores[1]} cores, ${d.ram_gb[0]} of ${d.ram_gb[1]} GB`
    } catch (e) {
      text = [OFF, OLD].includes(e.message) ? e.message : SILENT
      tip = { [OFF]: 'Start it in a terminal: loadcap start', [OLD]: 'This extension needs loadcap 0.6.0 or newer' }[text] || `Port ${port()}`
    }
    if (over || mine !== turn) return           // a later look has the word
    item.text = text
    item.tooltip = tip
    item.show()
    timer = setTimeout(look, vscode.window.state.focused ? LOOK_MS : 6 * LOOK_MS)
  }

  /** Does what the user clicked, and shows an error instead of throwing it. */
  const command = (name, does) => vscode.commands.registerCommand(name, async () => {
    try { await does() } catch (e) {
      vscode.window.showWarningMessage(e.message === OFF ? 'loadcap is off. Start it in a terminal: loadcap start' : `loadcap: ${e.message}`)
    }
    look()
  })
  const dashboard = () => vscode.env.openExternal(vscode.Uri.parse(`http://127.0.0.1:${port()}/`))
  const all = async (what, done) => {
    const { jobs: n, direct } = await ask('POST', `/${what}-all`)
    vscode.window.showInformationMessage(`loadcap: ${n} ${n === 1 ? 'job' : 'jobs'} ${done}.` +
      (direct ? ` ${direct} running without the queue ${direct === 1 ? 'goes' : 'go'} on.` : ''))
  }
  const pauseAll = () => all('pause', 'paused'), resumeAll = () => all('resume', 'resumed')

  async function menu() {
    const list = jobs(await ask('GET', '/state'))
    const pick = vscode.window.createQuickPick()
    pick.title = 'loadcap'
    pick.placeholder = list.length ? 'The button at the right of a job pauses or resumes it' : 'No jobs now'
    pick.items = [...list, { label: '', kind: vscode.QuickPickItemKind.Separator },
      { label: 'Open dashboard', does: dashboard },
      ...(list.length ? [{ label: 'Pause all jobs', does: pauseAll }, { label: 'Resume all jobs', does: resumeAll }] : [])]
    let does = null
    pick.onDidTriggerItemButton((e) => { does = () => ask('POST', e.item.route); pick.hide() })
    pick.onDidAccept(() => {
      does = pick.selectedItems[0] && pick.selectedItems[0].does
      if (does) pick.hide()         // Enter on a job does nothing: too easy to pause one by mistake
    })
    pick.show()
    await new Promise((resolve) => pick.onDidHide(resolve))
    pick.dispose()
    if (does) await does()
  }

  context.subscriptions.push(item, command('loadcap.menu', menu), command('loadcap.dashboard', dashboard),
    command('loadcap.pauseAll', pauseAll), command('loadcap.resumeAll', resumeAll),
    vscode.window.onDidChangeWindowState((s) => { if (s.focused) look() }),
    vscode.workspace.onDidChangeConfiguration((e) => { if (e.affectsConfiguration('loadcap')) look() }),
    { dispose() { over = true; clearTimeout(timer) } })
  return look()
}

module.exports = { activate, words, jobs }
