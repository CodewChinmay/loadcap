#!/usr/bin/env node
// `cypress install` twice at once, and after an interrupted one. Uses a small stand-in archive
// (6,001 small files with the layout of the real one), so it takes a minute and no download.
//   mkdir try && cd try && npm init -y && CYPRESS_INSTALL_BINARY=0 npm i cypress@16.7.0 && node browsers-cypress-install.mjs
// Works in a new temporary folder and deletes only that one. Needs `zip`.
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const cli = path.resolve('node_modules/cypress/bin/cypress');
const version = JSON.parse(fs.readFileSync('node_modules/cypress/package.json')).version;
const T = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'cypress-install-'));
const PER = 6000, root = { darwin: 'Cypress.app/Contents/Resources/app', linux: 'Cypress/resources/app' }[process.platform];
if (!root) throw new Error('macOS and Linux only');
const zip = path.join(T, 'cypress.zip'), app = path.join(T, 'src', root);
fs.mkdirSync(app, { recursive: true }); fs.writeFileSync(app + '/package.json', JSON.stringify({ version }));
for (let i = 0; i < PER; i++) { const d = `${app}/packages/p${i % 100}`; fs.mkdirSync(d, { recursive: true }); fs.writeFileSync(`${d}/f${i}.js`, 'x'.repeat(2000)); }
if (spawnSync('zip', ['-qry', zip, root.split('/')[0]], { cwd: T + '/src' }).status) throw new Error('zip failed');

const sleep = ms => new Promise(r => setTimeout(r, ms));
const files = d => fs.existsSync(d) ? fs.readdirSync(d, { recursive: true, withFileTypes: true }).filter(e => e.isFile()).length : 0;
const start = cache => spawn('node', [cli, 'install'], { detached: true, env: { ...process.env, CI: '1', NO_COLOR: '1', CYPRESS_INSTALL_BINARY: zip, CYPRESS_CACHE_FOLDER: cache } });
const end = (p, dir) => new Promise(ok => { let o = ''; p.stdout.on('data', d => o += d); p.stderr.on('data', d => o += d); p.on('close', code => ok({ code, seen: files(dir), said: /is installed in/.test(o) ? 'already installed' : 'installed it' })); });

try {
  console.log('Two at once (A starts first):');
  for (let i = 0; i < 12; i++) {
    const cache = path.join(T, 'two-' + i), dir = path.join(cache, version);
    const a = end(start(cache), dir); await sleep(i * 150); const b = end(start(cache), dir);
    const [x, y] = await Promise.all([a, b]);
    console.log(`  B ${i * 150} ms later: exit ${x.code}/${y.code}; B says "${y.said}" with ${y.seen} of ${PER + 1} files there`);
  }
  console.log('Interrupted (Ctrl-C), then installed again:');
  for (const ms of [500, 700, 900, 1100, 1300]) {
    const cache = path.join(T, 'cut-' + ms), dir = path.join(cache, version);
    const p = start(cache), done = end(p, dir); await sleep(ms); try { process.kill(-p.pid, 'SIGINT'); } catch {} await done;
    const r = await end(start(cache), dir);
    console.log(`  after ${ms} ms: the next install exits ${r.code}, says "${r.said}", ${r.seen} of ${PER + 1} files there`);
  }
} finally { fs.rmSync(T, { recursive: true, force: true }); }
