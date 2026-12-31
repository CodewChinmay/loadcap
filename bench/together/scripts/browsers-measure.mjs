#!/usr/bin/env node
// Can Playwright, Puppeteer and Cypress run twice at the same time?
//
//   node browsers-measure.mjs list
//   node browsers-measure.mjs <case> [<case> ...] [--rounds 10] [--port 8730] [--work DIR] [--keep]
//
// Everything (projects, browsers, caches, HOME of the tools) lives in one work folder: a new
// temporary one, or DIR. Nothing is deleted outside of it, and DIR must be new, empty or made by this script.
// Browser archives are downloaded once and then served by a small mirror on localhost, so that
// repeated installs don't load the projects' servers. Uses the ports PORT to PORT+9.
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';

const VERSIONS = { playwright: '1.66.1', playwrightOld: '1.65.0', puppeteer: '26.3.0', cypress: '16.7.0' };

// ---------- arguments and the work folder ----------
const args = process.argv.slice(2);
const opt = (name, def) => { const i = args.indexOf('--' + name); return i < 0 ? def : args.splice(i, 2)[1]; };
const flag = name => { const i = args.indexOf('--' + name); return i < 0 ? false : !!args.splice(i, 1); };
const ROUNDS = +opt('rounds', 10), PORT = +opt('port', 8730), KEEP = flag('keep');
const given = opt('work', '');
const MARK = '.two-at-once-work';
let WORK;
function openWork() {
  if (given) {
    fs.mkdirSync(given, { recursive: true });
    WORK = fs.realpathSync(given);
    if (fs.readdirSync(WORK).length && !fs.existsSync(path.join(WORK, MARK))) throw new Error(`${WORK} is not empty and not made by this script`);
  } else WORK = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'two-at-once-'));
  fs.writeFileSync(path.join(WORK, MARK), 'made by browsers-measure.mjs, may be deleted\n');
}
const at = (...p) => path.join(WORK, ...p);
function wipe(...p) { // deletes only below the work folder
  const t = path.resolve(at(...p));
  if (!p.length || !t.startsWith(WORK + path.sep) || !fs.existsSync(at(MARK))) throw new Error('refusing to delete ' + t);
  fs.rmSync(t, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
}
const write = (file, text) => { fs.mkdirSync(path.dirname(file), { recursive: true }); fs.writeFileSync(file, text); };
const sleep = ms => new Promise(r => setTimeout(r, ms));

// ---------- running things ----------
const clean = s => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, '').replaceAll(WORK, '<work>');
function baseEnv(home) {
  const h = at(home); fs.mkdirSync(path.join(h, 'tmp'), { recursive: true });
  const env = { ...process.env, HOME: h, CFFIXED_USER_HOME: h, XDG_CACHE_HOME: path.join(h, '.cache'), XDG_CONFIG_HOME: path.join(h, '.config'),
    TMPDIR: path.join(h, 'tmp') + '/', npm_config_cache: at('npm-cache'), npm_config_update_notifier: 'false', NO_COLOR: '1' };
  for (const k of ['CI', 'FORCE_COLOR', 'PLAYWRIGHT_BROWSERS_PATH', 'CYPRESS_INSTALL_BINARY', 'CYPRESS_CACHE_FOLDER']) delete env[k];
  return env;
}
function run(cmd, argv, { cwd, env = {}, home = 'home', timeout = 240e3 } = {}) {
  return new Promise(resolve => {
    const t0 = Date.now(); let out = '';
    const p = spawn(cmd, argv, { cwd, env: { ...baseEnv(home), ...env }, detached: true, stdio: ['ignore', 'pipe', 'pipe'] });
    const kill = setTimeout(() => { out += '\n[timeout]'; try { process.kill(-p.pid, 'SIGKILL'); } catch {} }, timeout);
    p.stdout.on('data', d => out += d); p.stderr.on('data', d => out += d);
    p.on('close', code => { clearTimeout(kill); resolve({ code, ms: Date.now() - t0, out: clean(out) }); });
  });
}
const pair = async (a, b, offset) => { const t0 = Date.now(); const pa = a(); await sleep(offset); const r = await Promise.all([pa, b()]); r.wall = Date.now() - t0; return r; };
const OFFSETS = [0, 200, 500, 1000, 1500, 2000, 3000, 100, 700, 2500];
const med = a => { const s = [...a].sort((x, y) => x - y); return s.length ? s[s.length >> 1] : null; };
const lines = (out, re, n = 4) => out.split('\n').map(s => s.trim()).filter(s => re.test(s)).slice(0, n);
const ERR = /error|fail|already|lock|cannot|not able|ENO|EADDR|doesn't exist|missing|corrupt|refused|timed out|timeout/i;

async function rounds(name, one, { n = ROUNDS, alone } = {}) {
  const single = [];
  if (alone) for (let i = 0; i < 3; i++) { const r = await alone(i); single.push(r.ms); if (r.code) console.log('  alone failed:', lines(r.out, ERR)); }
  const res = [];
  for (let i = 0; i < n; i++) {
    const r = await one(i, OFFSETS[i % OFFSETS.length]);
    res.push(r); console.log(`  ${name} round ${i + 1}: ${r.bad ? 'BAD ' : 'ok  '} ${r.note}`);
  }
  const bad = res.filter(r => r.bad);
  const sum = { case: name, rounds: n, bad: bad.length, alone_ms: med(single), two_ms: med(res.map(r => r.wall).filter(Boolean)),
    notes: Object.entries(res.reduce((m, r) => (m[r.note] = (m[r.note] || 0) + 1, m), {})), messages: [...new Set(res.flatMap(r => r.msgs || []))].slice(0, 12) };
  write(at('results', name + '.json'), JSON.stringify({ ...sum, offsets_ms: res.map((_, i) => OFFSETS[i % OFFSETS.length]), raw: res }, null, 1));
  console.log(JSON.stringify(sum, null, 1));
}

// ---------- the mirror ----------
const ORIGIN = { pw: 'https://cdn.playwright.dev/', cy: 'https://download.cypress.io/', pp: 'https://storage.googleapis.com/chrome-for-testing-public/' };
let hits = 0;
function mirror() {
  const busy = new Map();
  const fetchOnce = (key, url) => {
    const file = at('mirror', key.replace(/[^\w.-]+/g, '_'));
    if (fs.existsSync(file + '.json')) return Promise.resolve(file);
    if (!busy.has(file)) busy.set(file, (async () => {
      const r = await fetch(url); if (!r.ok) throw Object.assign(new Error(url + ' ' + r.status), { status: r.status });
      write(file, Buffer.from(await r.arrayBuffer()));
      write(file + '.json', JSON.stringify(Object.fromEntries([...r.headers].filter(([k]) => k.startsWith('x-amz-meta') || k === 'content-type'))));
      return file;
    })().finally(() => busy.delete(file)));
    return busy.get(file);
  };
  return new Promise((ok, no) => {
    const s = http.createServer(async (q, a) => {
      const m = /^\/(pw|cy|pp)\/(.*)$/.exec(q.url);
      try {
        const file = await fetchOnce(q.url, ORIGIN[m[1]] + m[2]);
        a.writeHead(200, { ...JSON.parse(fs.readFileSync(file + '.json')), 'content-length': fs.statSync(file).size });
        if (q.method === 'HEAD') return a.end();
        hits++; fs.createReadStream(file).pipe(a);
      } catch (e) { a.writeHead(e.status || 500).end(String(e)); }
    }).on('error', no).listen(PORT + 9, '127.0.0.1', () => ok(s));
  });
}
const M = k => `http://127.0.0.1:${PORT + 9}/${k}`;
const PW = { PLAYWRIGHT_DOWNLOAD_HOST: M('pw') }, CY = { CYPRESS_DOWNLOAD_MIRROR: M('cy') };
const PP = { PUPPETEER_CHROME_DOWNLOAD_BASE_URL: M('pp'), PUPPETEER_CHROME_HEADLESS_SHELL_DOWNLOAD_BASE_URL: M('pp') };

// what lies in a folder: path, size, link target; to compare an installed browser with one installed alone
function tree(dir, base = dir, out = []) {
  if (!fs.existsSync(dir)) return out;
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    const f = path.join(dir, e.name), r = path.relative(base, f);
    if (e.isDirectory()) tree(f, base, out);
    else out.push(r + ' ' + (e.isSymbolicLink() ? '-> ' + fs.readlinkSync(f) : fs.statSync(f).size));
  }
  return out;
}
const lost = (dir, want) => { const have = new Set(tree(dir)); return want.filter(x => !have.has(x)); };

async function npm(dir, pkg) {
  if (!fs.existsSync(path.join(dir, 'node_modules'))) {
    write(path.join(dir, 'package.json'), '{"name":"app","version":"1.0.0"}\n');
    const r = await run('npm', ['install', '--ignore-scripts', '--no-audit', '--no-fund', pkg], { cwd: dir });
    if (r.code) throw new Error(r.out);
  }
}

// ---------- Playwright ----------
const pwcli = (dir, argv, o = {}) => run('node', [path.join(dir, 'node_modules/@playwright/test/cli.js'), ...argv], { cwd: dir, ...o, env: { ...PW, ...o.env } });
const SERVER = `const http=require('http');const text=require('fs').readFileSync(__dirname+'/page.txt','utf8').trim();
const s=http.createServer((q,a)=>{a.setHeader('content-type','text/html');a.end('<h1>'+text+'</h1>')});
setTimeout(()=>s.listen(+(process.env.PORT??${PORT}),()=>console.log('Listening on http://localhost:'+s.address().port)),700);\n`;
async function pwProject(name, { config = '', page = '', trace = 'on-first-retry', text = 'correct', version = VERSIONS.playwright, browser = true } = {}) {
  const dir = at(name); await npm(dir, '@playwright/test@' + version);
  write(path.join(dir, 'playwright.config.js'), `const {defineConfig,devices}=require('@playwright/test');
module.exports=defineConfig({testDir:'./tests',fullyParallel:true,workers:2,reporter:[['list'],['html',{open:'never'}]],
use:{trace:'${trace}'},projects:[{name:'chromium',use:{...devices['Desktop Chrome']}}],${config}});\n`);
  write(path.join(dir, 'server.js'), SERVER); write(path.join(dir, 'page.txt'), text);
  for (let f = 0; f < 4; f++) write(path.join(dir, 'tests', `t${f}.spec.js`), `const {test,expect}=require('@playwright/test');
for (let i=0;i<3;i++) test('case '+i, async({page},info)=>{ ${page || `await page.setContent('<h1>correct</h1>');`}
 await expect(page.locator('h1')).toHaveText('correct',{timeout:1500});
 const shot=info.outputPath('shot.png'); await page.screenshot({path:shot}); await page.waitForTimeout(500);
 await info.attach('shot',{path:shot,contentType:'image/png'}); });\n`);
  wipe(name, 'test-results'); wipe(name, 'playwright-report');
  if (browser) { const r = await pwcli(dir, ['install', 'chromium-headless-shell']); if (r.code) throw new Error(r.out); }
  return dir;
}
const count = (out, w) => +(new RegExp(`(\\d+) ${w}`).exec(out) || [0, 0])[1];
const pwNote = r => `exit ${r.code}, ${count(r.out, 'passed')} passed, ${count(r.out, 'failed')} failed`;
const PWERR = /Error: |ENOENT|is already used|was not able|ERR_CONN|EADDRINUSE|doesn't exist|exited early/;
const pwRound = (r, bad, extra = '') => ({ bad, note: `A ${pwNote(r[0])}; B ${pwNote(r[1])}${extra}`, wall: r.wall, ms: [r[0].ms, r[1].ms], msgs: [...lines(r[0].out, PWERR), ...lines(r[1].out, PWERR)] });
const goto = `await page.goto('/');`;
const web = (o, port = PORT) => `use:{baseURL:'http://localhost:${port}'},webServer:{command:'node server.js',url:'http://localhost:${port}',${o}},`;
async function pwBoth(name, A, B, a, b, { env = [{}, {}], bad = r => r[0].code || r[1].code, fixedOffset, extra } = {}) {
  await rounds(name, async (i, off) => {
    const r = await pair(() => pwcli(A, ['test', ...a], { env: env[0] }), () => pwcli(B, ['test', ...b], { env: env[1] }), fixedOffset ?? off);
    return pwRound(r, !!bad(r), extra ? extra(r) : '');
  }, { alone: () => pwcli(A, ['test', ...a], { env: env[0] }) });
}
const shots = (dir, sub = 'test-results') => tree(path.join(dir, sub)).filter(f => /^[^/]+\/shot\.png /.test(f)).length;

// ---------- Puppeteer ----------
async function ppProject(name) {
  const dir = at(name); await npm(dir, 'puppeteer@' + VERSIONS.puppeteer);
  write(path.join(dir, 'work.mjs'), `import puppeteer from 'puppeteer';
const o=JSON.parse(process.env.OPTS||'{}');
const b=await puppeteer.launch({headless:true,args:['--no-sandbox'],timeout:15000,...o});
const text=process.env.TEXT||'x'; let good=0;
for(let i=0;i<10;i++){const p=await b.newPage();await p.setContent('<h1>'+text+i+'</h1>');await p.screenshot();
 if(await p.$eval('h1',e=>e.textContent)===text+i)good++;await new Promise(r=>setTimeout(r,200));await p.close();}
console.log('good '+good+' of 10');await b.close();process.exit(good===10?0:1);\n`);
  return dir;
}
const ppInstall = (dir, o = {}) => run('node', [path.join(dir, 'node_modules/puppeteer/install.mjs')], { cwd: dir, ...o, env: PP });
const ppWork = (dir, opts, text) => run('node', ['work.mjs'], { cwd: dir, env: { OPTS: JSON.stringify(opts), TEXT: text } });
const ppNote = r => `exit ${r.code} ${lines(r.out, /^good/)[0] || 'no result'}`;
async function ppBoth(name, o1, o2) {
  const A = await ppProject('pp-a'), B = await ppProject('pp-b'); const r = await ppInstall(A); if (r.code) throw new Error(r.out);
  await rounds(name, async (i, off) => {
    const [a, b] = [o1, o2].map(f => f(i)); const r = await pair(() => ppWork(A, a, 'a'), () => ppWork(B, b, 'b'), off);
    return { bad: !!(r[0].code || r[1].code), note: `A ${ppNote(r[0])}; B ${ppNote(r[1])}`, wall: r.wall, ms: [r[0].ms, r[1].ms], msgs: r.flatMap(x => lines(x.out, /Error: /)) };
  }, { alone: () => ppWork(A, o1(99), 'a') });
}

// ---------- Cypress ----------
const cycli = (dir, argv, o = {}) => run('node', [path.join(dir, 'node_modules/cypress/bin/cypress'), ...argv], { cwd: dir, ...o, env: { ...CY, ...o.env } });
async function cyProject(name, { config = '', browser = true } = {}) {
  const dir = at(name); await npm(dir, 'cypress@' + VERSIONS.cypress);
  write(path.join(dir, 'cypress.config.js'), `module.exports={allowCypressEnv:false,video:true,trashAssetsBeforeRuns:true,${config}e2e:{supportFile:false}};\n`);
  for (let f = 0; f < 3; f++) write(path.join(dir, `cypress/e2e/t${f}.cy.js`), `for(let i=0;i<3;i++)it('case '+i,()=>{
 cy.document().then(d=>{d.body.innerHTML='<h1>correct</h1>'});cy.get('h1').should('have.text','correct');cy.wait(400);cy.screenshot('t${f}-'+i);});\n`);
  if (browser) { const r = await cycli(dir, ['install']); if (r.code) throw new Error(r.out); }
  return dir;
}
const cyNote = r => `exit ${r.code}, ${/All specs passed/.test(r.out) ? 'all passed' : (lines(r.out, /of \d+ failed/)[0] || 'no summary')}`;
const CYERR = /error|ENO|EEXIST|EADDR|missing|failed|corrupt|could not|cannot|warning/i;

const cases = {
  'pw-two-folders': async () => { const A = await pwProject('pw-a'), B = await pwProject('pw-b'); await pwBoth('pw-two-folders', A, B, [], []); },
  'pw-same-folder': async () => { const A = await pwProject('pw-a'); await pwBoth('pw-same-folder', A, A, [], [], { extra: () => `; ${shots(A)} of 12 screenshots left` }); },
  'pw-same-folder-trace': async () => { const A = await pwProject('pw-a', { trace: 'on' }); await pwBoth('pw-same-folder-trace', A, A, [], [], { extra: () => `; ${shots(A)} of 12 screenshots left` }); },
  'pw-same-folder-fix': async () => { // an own output folder and an own report folder for each run
    const A = await pwProject('pw-a', { trace: 'on' });
    await pwBoth('pw-same-folder-fix', A, A, ['--output', 'results-a'], ['--output', 'results-b'], { env: [{ PLAYWRIGHT_HTML_OUTPUT_DIR: 'report-a' }, { PLAYWRIGHT_HTML_OUTPUT_DIR: 'report-b' }], extra: () => `; ${shots(A, 'results-a')}+${shots(A, 'results-b')} screenshots left` });
  },
  // both start their own server on the same fixed port; the page of B is broken, so B must fail its tests
  'pw-port-refuse': async () => { const c = web('reuseExistingServer:false'); const A = await pwProject('pw-a', { config: c, page: goto }), B = await pwProject('pw-b', { config: c, page: goto }); await pwBoth('pw-port-refuse', A, B, [], []); },
  'pw-port-refuse-broken': async () => { // the same with a broken page in B: its tests must never pass
    const c = web('reuseExistingServer:false'); const A = await pwProject('pw-a', { config: c, page: goto }), B = await pwProject('pw-b', { config: c, page: goto, text: 'BROKEN' });
    await pwBoth('pw-port-refuse-broken', A, B, [], [], { bad: r => r[1].code === 0 || r[0].code !== 0 });
  },
  'pw-port-reuse': async () => {
    const c = web('reuseExistingServer:!process.env.CI'); const A = await pwProject('pw-a', { config: c, page: goto }), B = await pwProject('pw-b', { config: c, page: goto, text: 'BROKEN' });
    const alone = await pwcli(B, ['test']); console.log('  B alone:', pwNote(alone));
    await pwBoth('pw-port-reuse', A, B, ['--repeat-each', '3'], [], { bad: r => r[1].code === 0 || r[0].code !== 0 });
  },
  // a dev server of folder A runs on the port; the page of B is broken, B's tests must fail
  'pw-beside-dev-server': async () => {
    const c = web('reuseExistingServer:!process.env.CI'); const A = await pwProject('pw-a', { config: c, page: goto }), B = await pwProject('pw-b', { config: c, page: goto, text: 'BROKEN' });
    await rounds('pw-beside-dev-server', async () => {
      const alone = await pwcli(B, ['test']); const dev = spawn('node', ['server.js'], { cwd: A, stdio: 'ignore' }); await sleep(1500);
      const r = await pwcli(B, ['test']); const ci = await pwcli(B, ['test'], { env: { CI: '1' } }); dev.kill(); await new Promise(ok => dev.exitCode !== null || dev.signalCode ? ok() : dev.on('close', ok));
      return { bad: r.code === 0, note: `B alone ${pwNote(alone)}; beside the server of A ${pwNote(r)}; the same with CI=1 ${pwNote(ci)}`, msgs: lines(ci.out, PWERR) };
    });
  },
  // A runs a third of the tests, so it ends first and takes the shared server with it
  'pw-port-reuse-ends': async () => { const c = web('reuseExistingServer:!process.env.CI'); const A = await pwProject('pw-a', { config: c, page: goto }), B = await pwProject('pw-b', { config: c, page: goto }); await pwBoth('pw-port-reuse-ends', A, B, ['t0'], [], { fixedOffset: 1800 }); },
  'pw-port-fix': async () => { // port 0: the server picks a free port, Playwright reads it from the output
    const c = `use:{baseURL:'http://localhost:'+process.env.WEB_PORT},webServer:{command:'node server.js',env:{PORT:'0'},wait:{stdout:/Listening on http:\\/\\/localhost:(?<web_port>\\d+)/}},`;
    const A = await pwProject('pw-a', { config: c, page: goto }), B = await pwProject('pw-b', { config: c, page: goto, text: 'BROKEN' });
    await pwBoth('pw-port-fix', A, B, [], [], { bad: r => r[1].code === 0 || r[0].code !== 0 });
  },
  'pw-install-two': async () => {
    const A = await pwProject('pw-a', { browser: false }), B = await pwProject('pw-b', { browser: false }); const home = 'home-install', cache = [home, 'pw-browsers'];
    const env = { PLAYWRIGHT_BROWSERS_PATH: at(...cache) }; const inst = d => pwcli(d, ['install', 'chromium-headless-shell'], { home, env });
    wipe(...cache); await inst(A); const want = tree(at(...cache)).filter(f => !f.startsWith('.links'));
    await rounds('pw-install-two', async (i, off) => {
      wipe(...cache); hits = 0; const dirs = i % 2 ? [A, A] : [A, B]; const r = await pair(() => inst(dirs[0]), () => inst(dirs[1]), off % 1500); const miss = lost(at(...cache), want);
      return { bad: !!(r[0].code || r[1].code || miss.length), note: `${i % 2 ? 'same folder' : 'two folders'}: exit ${r[0].code}/${r[1].code}, ${miss.length} of ${want.length} files missing, ${hits} downloads`, wall: r.wall, msgs: r.flatMap(x => lines(x.out, PWERR)) };
    }, { alone: async () => { wipe(...cache); return inst(A); } });
    wipe(home);
  },
  // two folders on the old version share browsers that only A installed; A moves to the new version and installs while B tests
  'pw-install-beside-test': async () => gc('pw-install-beside-test', {}, false),
  'pw-install-beside-test-fix-own-install': async () => gc('pw-install-beside-test-fix-own-install', {}, true),
  'pw-install-beside-test-fix-no-gc': async () => gc('pw-install-beside-test-fix-no-gc', { PLAYWRIGHT_SKIP_BROWSER_GC: '1' }, false),

  'pp-install-two': async () => {
    const A = await ppProject('pp-a'), B = await ppProject('pp-b'); const home = 'home-install', cache = [home, '.cache/puppeteer']; const inst = d => ppInstall(d, { home });
    fs.mkdirSync(at(home), { recursive: true }); wipe(...cache); const first = await inst(A); if (first.code) throw new Error(first.out); const want = tree(at(...cache));
    await rounds('pp-install-two', async (i, off) => {
      wipe(...cache); hits = 0; const dirs = i % 2 ? [A, A] : [A, B]; const r = await pair(() => inst(dirs[0]), () => inst(dirs[1]), off % 1500); const miss = lost(at(...cache), want);
      return { bad: !!(r[0].code || r[1].code || miss.length), note: `${i % 2 ? 'same folder' : 'two folders'}: exit ${r[0].code}/${r[1].code}, ${miss.length} of ${want.length} files missing, ${hits} downloads`, wall: r.wall, msgs: r.flatMap(x => lines(x.out, ERR)) };
    }, { alone: async () => { wipe(...cache); return inst(A); } });
    wipe(home);
  },
  'pp-two-folders': () => ppBoth('pp-two-folders', () => ({}), () => ({})),
  'pp-same-profile': () => ppBoth('pp-same-profile', i => ({ userDataDir: at('profiles', 'p' + i) }), i => ({ userDataDir: at('profiles', 'p' + i) })),
  'pp-same-profile-fix': () => ppBoth('pp-same-profile-fix', i => ({ userDataDir: at('profiles', 'a' + i) }), i => ({ userDataDir: at('profiles', 'b' + i) })),
  'pp-same-debug-port': () => ppBoth('pp-same-debug-port', () => ({ debuggingPort: PORT + 1 }), () => ({ debuggingPort: PORT + 1 })),

  'cy-install-two': async () => {
    const A = await cyProject('cy-a', { browser: false }), B = await cyProject('cy-b', { browser: false }); const home = 'home-install', cache = [home, 'cypress-cache'];
    const env = { CYPRESS_CACHE_FOLDER: at(...cache) }; const inst = d => cycli(d, ['install'], { home, env });
    fs.mkdirSync(at(home), { recursive: true }); wipe(...cache); const first = await inst(A); if (first.code) throw new Error(first.out); const want = tree(at(...cache));
    await rounds('cy-install-two', async (i, off) => {
      wipe(...cache); hits = 0; let early, atB; // what B can do with the browser at the moment its own install has ended
      const r = await pair(() => inst(A), async () => { const x = await inst(B); atB = lost(at(...cache), want).length; early = await cycli(B, ['verify'], { home, env }); return x; }, off * 5);
      const miss = lost(at(...cache), want), after = await inst(A), check = await cycli(A, ['verify'], { home, env });
      const said = /is installed in/.test(r[1].out) ? 'B says "is installed"' : 'B installs itself';
      return { bad: !!(r[0].code || r[1].code || miss.length || check.code || atB || early.code), note: `exit ${r[0].code}/${r[1].code}, ${said}, B's browser is ${atB ? 'incomplete' : 'complete'} when its install ends and verify exits ${early.code}; at the end ${miss.length ? 'files missing' : 'complete'}, next install exit ${after.code}, verify exit ${check.code}`,
        offset: off * 5, missing_when_B_ends: atB, missing_at_end: miss.length, of: want.length, wall: r.wall, ms: [r[0].ms, r[1].ms],
        msgs: [r[0], r[1], early, after, check].flatMap(x => lines(x.out, CYERR)), out: [r[0], r[1], early, after, check].filter(x => x.code).map(x => x.out.slice(-1500)) };
    }, { alone: async () => { wipe(...cache); return inst(A); } });
    wipe(home);
  },
  'cy-two-folders': async () => { const A = await cyProject('cy-a'), B = await cyProject('cy-b'); await cyBoth('cy-two-folders', A, B); },
  'cy-same-folder': async () => { const A = await cyProject('cy-a'); await cyBoth('cy-same-folder', A, A); },
  'cy-same-folder-fix': async () => { const A = await cyProject('cy-a'); await cyBoth('cy-same-folder-fix', A, A, ['a', 'b'].map(x => ['--config', `videosFolder=out-${x}/videos,screenshotsFolder=out-${x}/screenshots`])); },
  'cy-same-port': async () => { const A = await cyProject('cy-a', { config: `port:${PORT + 2},` }), B = await cyProject('cy-b', { config: `port:${PORT + 2},` }); await cyBoth('cy-same-port', A, B); },
};
async function gc(name, env, own) {
  const NEW = await pwProject('pw-a', { browser: false }), OLD = await pwProject('pw-old-a', { version: VERSIONS.playwrightOld, browser: false }), B = await pwProject('pw-old-b', { version: VERSIONS.playwrightOld, browser: false });
  const cache = ['home', 'gc-browsers']; env = { ...env, PLAYWRIGHT_BROWSERS_PATH: at(...cache) }; const inst = d => pwcli(d, ['install', 'chromium-headless-shell'], { env });
  await rounds(name, async (i, off) => {
    wipe(...cache); await inst(OLD); if (own) await inst(B);
    const alone = await pwcli(B, ['test'], { env }); // works before
    wipe('home', 'gc-browsers', '.links', fs.readdirSync(at(...cache, '.links')).find(f => fs.readFileSync(at(...cache, '.links', f), 'utf8').includes('pw-old-a'))); // the upgrade: that folder no longer holds the old version
    const r = await pair(() => pwcli(B, ['test'], { env }), () => inst(NEW), off); const next = await pwcli(B, ['test'], { env });
    return { bad: !!(r[0].code || r[1].code || next.code), note: `before exit ${alone.code}; test beside install exit ${r[0].code}; install exit ${r[1].code}; next test alone exit ${next.code}`, wall: r.wall, msgs: [...lines(r[1].out, /Removing/), ...lines(r[0].out, PWERR), ...lines(next.out, PWERR)] };
  });
}
async function cyBoth(name, A, B, extra = [[], []]) {
  const files = () => [A, B].map(d => tree(d).filter(f => !f.startsWith('node_modules') && /\.(png|mp4) /.test(f)).length).join('/');
  await rounds(name, async (i, off) => {
    for (const d of new Set([A, B])) for (const s of ['cypress/videos', 'cypress/screenshots', 'out-a', 'out-b']) wipe(path.basename(d), s);
    const r = await pair(() => cycli(A, ['run', ...extra[0]]), () => cycli(B, ['run', ...extra[1]]), off);
    return { bad: !!(r[0].code || r[1].code), note: `A ${cyNote(r[0])}; B ${cyNote(r[1])}; pictures and videos left ${files()}`, wall: r.wall, ms: [r[0].ms, r[1].ms], msgs: r.flatMap(x => lines(x.out, CYERR)), out: r.filter(x => x.code).map(x => x.out.slice(0, 3000)) };
  }, { alone: () => cycli(A, ['run', ...extra[0]]) });
}

if (!args.length || args[0] === 'list') { console.log(Object.keys(cases).join('\n')); process.exit(0); }
for (const c of args) if (!cases[c]) { console.error('unknown case ' + c); process.exit(2); }
// Two installs into one folder leave a half unpacked Cypress.app. When a case then opens it, macOS shows
// "Cypress is damaged and can't be opened" in a window, again and again.
if (process.platform === 'darwin' && args.some(c => c.startsWith('cy-'))) { console.error('the cy-* cases are switched off on macOS: they make it warn of a damaged app again and again'); process.exit(3); }
openWork();
const server = await mirror();
try {
  for (const c of args) { console.log(`\n== ${c} (load ${os.loadavg()[0].toFixed(0)}, ${os.cpus().length} cores)`); try { await cases[c](); } catch (e) { console.log('  CASE FAILED', clean(String(e.stack || e)).slice(0, 1500)); process.exitCode = 1; } }
} finally {
  server.close(); server.closeAllConnections();
  if (KEEP || given) console.log('\nkept: ' + WORK + ' (results/*.json)');
  else fs.rmSync(WORK, { recursive: true, force: true, maxRetries: 5, retryDelay: 200 });
}
