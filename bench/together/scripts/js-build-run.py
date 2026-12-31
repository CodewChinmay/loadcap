#!/usr/bin/env python3
"""What happens when Vite, Next.js, webpack or tsup/esbuild run twice at once?

  python3 js-build-run.py --install                 # once: installs the tools with npm (about 600 MB)
  python3 js-build-run.py vite-build next-dev ...   # any of the trials below; no name: list them

Everything lies in ONE work folder (--work, default ./two-at-once-js-build), which the script makes and
marks itself; it deletes only below that folder, and only when the mark is there. Needs Node 22.18+ and npm.
CPUS=2 in the environment limits Next's workers; GOMAXPROCS, RAYON_NUM_THREADS and TOKIO_WORKER_THREADS do it for the others.
Servers use --port (default 8710) and the ports after it. Each result is one line of JSON.
"""
import argparse, collections, hashlib, json, os, pathlib, re, signal, subprocess, sys, time
import urllib.error, urllib.request

MARK = ".two-at-once-js-build"
TOOLS = {
    "vite": ["vite@8.4.6", "react", "react-dom", "lodash-es", "date-fns", "three"],
    "next": ["next@16.5.3", "react", "react-dom", "typescript@5", "@types/react", "@types/node"],
    "webpack": ["webpack@5.114.5", "webpack-cli@8.0.0", "webpack-dev-server@6.4.1", "react", "react-dom", "lodash-es"],
    "tsup": ["tsup@9.0.0", "esbuild@0.28.2", "typescript@5"],
}
STAGGER = [0, 0, .1, .2, .3, .4, .5, .6, .75, .9]   # start of the second run, as a part of the time one run takes alone
W = None
ARGS = None


# --- files -----------------------------------------------------------------------------------------------
def wipe(p):
    p = pathlib.Path(p)
    if not (W / MARK).is_file() or W not in p.resolve().parents:
        sys.exit(f"refusing to delete {p}")
    if p.is_symlink():
        p.unlink()
    elif p.exists():
        subprocess.run(["rm", "-rf", str(p)], check=True)


def clone(a, b):
    wipe(b)
    b.parent.mkdir(parents=True, exist_ok=True)
    flag = ["-c"] if sys.platform == "darwin" else ["--reflink=auto"]
    subprocess.run(["cp", *flag, "-R", str(a), str(b)], check=True)


def w(p, s):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s)


def modules(src, groups, per, ext="ts"):
    """groups x per small modules; each group is one lazily loaded chunk that adds its numbers up."""
    t = ": number" if ext == "ts" else ""
    for g in range(groups):
        for i in range(per):
            w(src / f"g{g}" / f"m{i}.{ext}", f"export const v{t} = {g * 1000 + i};\n" + "".join(
                f"export function f{k}(x{t}){t} {{ return (x * {k + 3} + v) % {997 + i}; }}\n" for k in range(12)))
        w(src / f"g{g}" / f"index.{ext}", "".join(f"import * as m{i} from './m{i}';\n" for i in range(per)) +
          f"export default function run(){t} {{ return " + " + ".join(f"m{i}.v + m{i}.f1(2)" for i in range(per)) + "; }\n")


def project(tool, who):
    d = W / tool / who
    clone(W / "base" / tool, d)
    if tool == "vite":
        modules(d / "src", 60, 80)
        w(d / "index.html", f'<!doctype html><title>{who}</title><div id="root"></div><script type="module" src="/src/main.ts"></script>')
        w(d / "src/who.ts", f"export const who = 'WHO-{who}-' + import.meta.env.MODE;\n")
        w(d / "src/main.ts", "import { createElement } from 'react';\nimport { createRoot } from 'react-dom/client';\n"
          "import * as _ from 'lodash-es';\nimport * as dates from 'date-fns';\nimport * as three from 'three';\nimport { who } from './who';\n"
          "console.log(who, Object.keys(_).length, Object.keys(dates).length, Object.keys(three).length);\n"
          "const groups = import.meta.glob('./g*/index.ts');\n"
          "createRoot(document.getElementById('root')!).render(createElement('p', null, who));\n"
          "for (const k in groups) groups[k]().then((m: any) => console.log(m.default()));\n")
        w(d / "vite.config.js", f"export default {{ server: {{ port: {ARGS.port} }}, preview: {{ port: {ARGS.port} }}, build: {{ sourcemap: true, "
          "outDir: process.env.OUT || 'dist' }, cacheDir: process.env.CACHE || 'node_modules/.vite' };\n")
    if tool == "webpack":
        modules(d / "src", 40, 60, "js")
        w(d / "src/who.js", f"export const who = 'WHO-{who}-' + process.env.NODE_ENV;\n")
        w(d / "src/index.js", "import { createElement } from 'react';\nimport { createRoot } from 'react-dom/client';\nimport * as _ from 'lodash-es';\n"
          "import { who } from './who';\nconsole.log(who, Object.keys(_).length, createElement, createRoot);\n" +
          "".join(f"import('./g{g}').then((m) => console.log(m.default()));\n" for g in range(40)))
        w(d / "webpack.config.js", "module.exports = (env, argv) => ({ entry: './src/index.js', cache: { type: 'filesystem' }, devtool: 'source-map',\n"
          "  output: { path: require('path').resolve(__dirname, process.env.OUT || 'dist'), filename: '[name].[contenthash].js', clean: true },\n"
          "  performance: { hints: false }, devServer: { open: false } });\n")
    if tool == "tsup":
        modules(d / "src", 12, 60)
        for g in range(12):
            w(d / f"src/e{g}.ts", f"import run from './g{g}/index';\nexport * from './g{g}/m1';\nexport const who = 'WHO-{who}';\nexport {{ run }};\n")
        w(d / "tsconfig.json", '{"compilerOptions":{"target":"es2022","module":"esnext","moduleResolution":"bundler","strict":true,"skipLibCheck":true,"types":[]},"include":["src"]}')
        w(d / "tsup.config.ts", "export default { entry: ['src/e*.ts'], format: ['esm', 'cjs'], dts: true, sourcemap: true, clean: true, outDir: process.env.OUT || 'dist' };\n")
    if tool == "next":
        modules(d / "lib", 12, 30)
        w(d / "app/layout.tsx", "export default function L({ children }: { children: React.ReactNode }) { return <html><body>{children}</body></html>; }\n")
        w(d / "app/page.tsx", f"export default function P() {{ return <p>WHO-{who}</p>; }}\n")
        for g in range(12):
            w(d / f"app/p{g}/page.tsx", f"import run from '../../lib/g{g}';\nexport default function P() {{ return <p>WHO-{who} {{run()}}</p>; }}\n")
        w(d / "next.config.js", "module.exports = { distDir: process.env.OUT || '.next', generateBuildId: () => 'fixed',\n  experimental: process.env.CPUS ? { cpus: +process.env.CPUS } : {} };\n")
        w(d / "tsconfig.json", json.dumps({"compilerOptions": {"target": "ES2022", "lib": ["dom", "esnext"], "strict": True, "noEmit": True, "module": "esnext",
          "moduleResolution": "bundler", "jsx": "react-jsx", "skipLibCheck": True, "esModuleInterop": True, "resolveJsonModule": True, "isolatedModules": True,
          "allowJs": True, "incremental": True, "plugins": [{"name": "next"}]}, "include": ["next-env.d.ts", "**/*.ts", "**/*.tsx", ".next/types/**/*.ts", ".next/dev/types/**/*.ts"],
          "exclude": ["node_modules"]}, indent=2))
    return d


def manifest(d, keep=None):
    out = {}
    for r, _, fs in os.walk(d):
        for f in fs:
            p = os.path.join(r, f)
            rel = os.path.relpath(p, d)
            if keep and not re.search(keep, rel):
                continue
            try:
                out[rel] = hashlib.sha1(open(p, "rb").read()).hexdigest()
            except OSError:
                out[rel] = "gone"
    return out


def compare(want, got):
    miss = [k for k in want if k not in got]
    diff = [k for k in want if k in got and got[k] != want[k]]
    extra = [k for k in got if k not in want]
    return None if not (miss or diff or extra) else dict(missing=len(miss), different=len(diff), extra=len(extra), of=len(want), example=(miss + diff + extra)[0])


# --- processes -------------------------------------------------------------------------------------------
class Run:
    n = 0

    def __init__(self, cmd, cwd, **env):
        Run.n += 1
        self.log = W / "logs" / f"{Run.n}.log"
        self.log.parent.mkdir(exist_ok=True)
        e = {**os.environ, "NEXT_TELEMETRY_DISABLED": "1", "NO_COLOR": "1", **env}
        e.pop("CI", None); e.pop("FORCE_COLOR", None)
        self.t0 = time.time()
        self.code = self.secs = None
        self.p = subprocess.Popen(["node", *cmd], cwd=cwd, env=e, stdout=open(self.log, "w"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)

    def poll(self):
        if self.code is None:
            pid, st, ru = os.wait4(self.p.pid, os.WNOHANG)
            if pid:
                self.code = self.p.returncode = os.waitstatus_to_exitcode(st)
                self.secs, self.cpu, self.rss = time.time() - self.t0, ru.ru_utime + ru.ru_stime, ru.ru_maxrss / (2**20 if sys.platform == "darwin" else 2**10)
        return self.code

    def wait(self, limit=300):
        while self.poll() is None:
            if time.time() - self.t0 > limit:
                self.stop(); self.code = "timeout"; break
            time.sleep(.01)
        return self

    def text(self):
        return re.sub(r"\x1b\[[0-9;]*m", "", self.log.read_text(errors="replace"))

    def until(self, rx, limit=90):
        while time.time() - self.t0 < limit:
            m = re.search(rx, self.text())
            if m or self.poll() is not None:
                return m or re.search(rx, self.text())
            time.sleep(.05)

    def stop(self):
        """ends only the process group this script started"""
        if self.poll() is None:
            for s in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(self.p.pid, s)
                except ProcessLookupError:
                    pass
                t = time.time()
                while self.poll() is None and time.time() - t < 5:
                    time.sleep(.05)
                if self.code is not None:
                    break


def errors(r):
    """the lines that name the trouble, with numbers and folders made equal"""
    ls = [l.strip() for l in r.text().splitlines() if re.search(r"error|EADDR|ENO|EEXIST|Another|Pass --|in use|⨯", l, re.I) and not re.search(r"^\s*at ", l)]
    t = " / ".join(ls[:3] or r.text().strip().splitlines()[:2] or ["(nothing)"]).replace(str(W), "<work>")
    return re.sub(r"PID:?\s+\d+", "PID <n>", t)[:400]


def get(url):
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")
    except OSError as e:
        return 0, str(e)


def say(**k):
    k["load"] = round(os.getloadavg()[0])
    print(json.dumps(k), flush=True)
    with open(W / "results.jsonl", "a") as f:
        f.write(json.dumps(k) + "\n")


BIN = {"vite": "node_modules/vite/bin/vite.js", "next": "node_modules/next/dist/bin/next", "webpack": "node_modules/webpack/bin/webpack.js", "tsup": "node_modules/tsup/dist/cli-default.js"}
BUILD = {"vite": ["build"], "next": ["build"], "webpack": ["--mode", "production"], "tsup": []}
OUT = {"vite": "dist", "next": ".next", "webpack": "dist", "tsup": "dist"}
KEEP = {"next": r"^BUILD_ID$|^server/app/.*\.html$"}   # the rest of .next isn't the same from run to run


def build(tool, d, *more, **env):
    return Run([BIN[tool], *BUILD[tool], *more], d, **env)


def median(x):
    x = sorted(x)
    return round(x[len(x) // 2], 2) if x else None


def reference(tool, d, *more, **env):
    """one run to warm up, then two alone; their results must be equal, otherwise nothing can be compared"""
    out = d / env.get("OUT", OUT[tool])
    ms, ts = [], []
    for i in range(3):
        r = build(tool, d, *more, **env).wait()
        if r.code != 0:
            sys.exit(r.text()[-3000:])
        ms.append(manifest(out, KEEP.get(tool))); ts.append(r.secs)
    c = compare(ms[1], ms[2])
    if c or not ms[1]:
        sys.exit(f"{tool}: two runs alone differ: {c}")
    return ms[1], median(ts[1:]), r


def pair(tool, a, b, wa, wb, T, i, moreb=(), envb={}, enva={}):
    """second run starts after a part of T. Looks at the folder when each one ends, and at the end."""
    kb = STAGGER[(i + ARGS.first) % len(STAGGER)]
    oa, ob = a / enva.get("OUT", OUT[tool]), b / envb.get("OUT", OUT[tool])
    t0 = time.time()
    ra = build(tool, a, **enva)
    time.sleep(kb * T)
    rb = build(tool, b, *moreb, **envb)
    at = {}
    while len(at) < 2:
        for n, r, o, want in (("first", ra, oa, wa), ("second", rb, ob, wb)):
            if n not in at and r.poll() is not None:
                at[n] = compare(want, manifest(o, KEEP.get(tool)))
        time.sleep(.005)
    end = manifest(oa, KEEP.get(tool))
    return ra, rb, at, end, time.time() - t0, kb


def builds(tool, where, second=(), envb={}, enva={}, tag="", rounds=None):
    a = project(tool, "a")
    b = project(tool, "b") if where == "two_folders" else a
    wa, T, one = reference(tool, a, **enva)
    wb = reference(tool, b, *second, **envb)[0] if (b != a or second or envb) else wa
    c, msgs, ex, wall, secs = collections.Counter(), collections.Counter(), {}, [], []
    n = rounds or ARGS.rounds
    for i in range(n):
        ra, rb, at, end, t, k = pair(tool, a, b, wa, wb, T, i, second, envb, enva)
        if k == 0:
            wall.append(t)
        secs += [ra.secs, rb.secs]
        for nme, r in (("first", ra), ("second", rb)):
            if r.code != 0:
                c[nme + " failed"] += 1
                msgs[errors(r)] += 1
                ex.setdefault("log", str(r.log.relative_to(W)))
            elif at[nme]:
                x = at[nme]
                c[nme + (" said success, but files were missing" if x["missing"] else " said success, but files were not its own" if x["different"] else " said success, files of the other run lay beside its own")] += 1
                ex.setdefault(nme, {"start": k, **x})
        if where == "same_folder" and enva.get("OUT") == envb.get("OUT"):
            f = [compare(x, end) for x in (wa, wb)]
            if all(f):
                c["at the end: files missing" if min(x["missing"] for x in f) else "at the end: a mixture of both"] += 1
                ex.setdefault("final", {"start": k, **f[1]})
        c["rounds where something was wrong"] += bool(ra.code or rb.code or any(x and x["missing"] + x["different"] for x in at.values()))
    after = build(tool, a, **enva).wait()
    left = compare(wa, manifest(a / enva.get("OUT", OUT[tool]), KEEP.get(tool)))
    seq = []
    for i in range(3):
        t = time.time(); build(tool, a, **enva).wait(); build(tool, b, *second, **envb).wait(); seq.append(time.time() - t)
    say(tool=tool, trial=f"build {where} {tag}".strip(), rounds=n, counts=dict(c), messages=dict(msgs), example=ex, alone_s=round(T, 2), alone_cpu_s=round(one.cpu, 2), alone_mb=round(one.rss),
        both_started_together_s=median(wall), one_after_the_other_s=median(seq), each_s=median(secs), next_run_alone={"exit": after.code, "wrong": left})


# --- dev servers -----------------------------------------------------------------------------------------
def dev(tool, d, port=None, **env):
    if tool == "vite":
        return Run([BIN[tool], *(["--port", str(port), "--strictPort"] if port else [])], d, **env)
    if tool == "next":   # Next moves on to the next port only when nobody named one; its own default 3000 is replaced by --port in this copy
        f = d / "node_modules/next/dist/bin/next"
        f.write_text(f.read_text().replace(".default(3000)", f".default({ARGS.port})"))
        return Run([BIN[tool], "dev", *(["-p", str(port)] if port else [])], d, **env)
    return Run(["node_modules/webpack-cli/bin/cli.js", "serve", "--mode", "development", *(["--port", str(port)] if port else [])], d, **{"WEBPACK_DEV_SERVER_BASE_PORT": str(ARGS.port), **env})


URL = r"(https?://localhost:(\d+))"


def content(tool, base):
    """what a browser would load: is it all there, and whose is it?"""
    bad, who = [], set()
    if tool == "next":
        for p in ("/", "/p3"):
            s, t = get(base + p)
            who |= set(re.findall(r"WHO-(\w)", t))
            if s != 200:
                bad.append((p, s))
    elif tool == "webpack":
        s, t = get(base + "/webpack-dev-server")
        js = re.findall(r'href="([^"]+\.js)"', t)
        for p in js:
            s, t = get(base + "/" + p.lstrip("/"))
            who |= set(re.findall(r"WHO-(\w)", t))
            if s != 200:
                bad.append((p, s))
        if not js:
            bad.append(("no files", s))
    else:
        s, t = get(base + "/src/main.ts")
        deps = re.findall(r'"(/[^"]*deps/[^"]+\.js[^"]*)"', t)
        who |= set(re.findall(r"WHO-(\w)", get(base + "/src/who.ts")[1]))
        if s != 200 or not deps:
            bad.append(("/src/main.ts", s, len(deps)))
        seen = set()
        while deps:
            p = deps.pop()
            if p in seen:
                continue
            seen.add(p)
            s, t = get(base + p)
            if s != 200:
                bad.append((p, s))
            deps += [p.rsplit("/", 1)[0] + "/" + x for x in re.findall(r'(?:from|import)\s*"\./([^"]+\.js[^"]*)"', t)]
            deps += re.findall(r'"(/[^"]*deps/[^"]+\.js[^"]*)"', t)
    return bad, sorted(who)


CACHE = {"vite": "node_modules/.vite", "next": ".next", "webpack": "node_modules/.cache"}


def devs(tool, where, port=None, second_env={}, cold=True, tag="", linked=False, other=False, rounds=None):
    a = project(tool, "a")
    b = project(tool, "b") if where == "two_folders" else a
    if linked:   # the worktree b has a link to a's node_modules
        wipe(b / "node_modules"); (b / "node_modules").symlink_to(a / "node_modules")
    if other:    # and b imports other packages than a, as on a branch that adds and removes one
        f = b / "src/main.ts"
        f.write_text(f.read_text().replace("import * as three from 'three';", "import * as three from 'date-fns/locale';\nimport { flushSync } from 'react-dom';\nconsole.log(flushSync);"))
    c, msgs, ex = collections.Counter(), collections.Counter(), {}
    n = rounds or ARGS.rounds
    for i in range(n):
        if cold:
            for d in {a, b}:
                if not (linked and d == b):
                    wipe(d / CACHE[tool])
        ra = dev(tool, a, port)
        how = (i + ARGS.first) % 3      # the second server starts 0: when the first is up and its page was opened, 1: at the same time, 2: when the first is up
        if how != 1:
            m = ra.until(URL)
            if how == 0 and m:
                content(tool, m.group(1))
        rb = dev(tool, b, port, **second_env)
        ma, mb = ra.until(URL), rb.until(URL)
        for _ in range(2):
            time.sleep(.3)
            res = [content(tool, m.group(1)) if m and r.poll() is None else None for m, r in ((ma, ra), (mb, rb))]
        bad = False
        for nme, r, m, x, me in (("first", ra, ma, res[0], "a"), ("second", rb, mb, res[1], b.name)):
            if r.poll() is not None or not m:
                c[nme + " ended"] += 1; bad = True
                msgs[errors(r)] += 1
                ex.setdefault("log", str(r.log.relative_to(W)))
                continue
            c[f"{nme} on port +{int(m.group(2)) - ARGS.port}"] += 1
            for l in r.text().splitlines():
                if re.search(r"in use|trying another", l):
                    msgs[l.strip()[:200]] += 1
            if x and x[0]:
                c[nme + " served missing files"] += 1; bad = True
                ex.setdefault(nme, x[0][:3]); ex.setdefault("log", str(r.log.relative_to(W)))
                time.sleep(10)
                c[nme + " still served missing files 10 s later"] += bool(content(tool, m.group(1))[0])
            if x and x[1] != [me]:
                c[f"{nme} served {x[1]}"] += 1; bad = True
        if where == "two_folders" and not port and mb and rb.poll() is None:   # somebody who opens the usual port, meaning b
            who = content(tool, f"http://localhost:{ARGS.port}")[1]
            c[f"usual port shows folder {who}"] += 1
        c["rounds where something was wrong"] += bad
        if bad:
            c["wrong when the second started " + ("after the first page load", "at the same time", "before the first page load")[how]] += 1
        ra.stop(); rb.stop()
        time.sleep(.2)
    say(tool=tool, trial=f"dev {where} {tag}".strip(), rounds=n, cold_cache=cold, counts=dict(c), messages=dict(msgs), example=ex)


def dev_beside_build(tool, rounds=None, enva={}, tag=""):
    """a dev server runs, somebody builds in the same folder"""
    a = project(tool, "a")
    want, T, _ = reference(tool, a, **enva)
    c, msgs, ex = collections.Counter(), collections.Counter(), {}
    n = rounds or ARGS.rounds
    r = dev(tool, a)
    m = r.until(URL)
    first = content(tool, m.group(1))
    for i in range(n):
        x = build(tool, a, **enva)
        while x.poll() is None:
            bad = content(tool, m.group(1))
            if bad[0] or bad[1] != ["a"]:
                c["dev server served missing or wrong files while the build ran"] += 1; ex.setdefault("during", str(bad)[:300])
            time.sleep(.1)
        if x.code != 0:
            c["build failed"] += 1
            msgs[x.text().strip()[:300].replace(str(W), "<work>")] += 1
        elif (d := compare(want, manifest(a / enva.get("OUT", OUT[tool]), KEEP.get(tool)))):
            c["build result wrong"] += 1; ex.setdefault("build", d)
        if r.poll() is not None or content(tool, m.group(1))[0]:
            c["dev server broken after the build"] += 1
    c["dev server restarted or reloaded"] = len(re.findall(r"restart|reload|Found a change", r.text()))
    r.stop()
    say(tool=tool, trial=f"build beside dev {tag}".strip(), rounds=n, counts=dict(c), messages=dict(msgs), example=ex, dev_before=str(first))


def serve_beside_build(tool, rounds=None):
    """the built result is being served (vite preview, next start) while a new build runs in the same folder"""
    a = project(tool, "a")
    want, T, _ = reference(tool, a)
    paths = ["/" + k for k in want if k.endswith(".js")][:15] if tool == "vite" else ["/", "/p3"]
    c, ex, n = collections.Counter(), {}, rounds or ARGS.rounds
    r = Run([BIN[tool], *(["preview"] if tool == "vite" else ["start", "-p", str(ARGS.port)])], a)
    base = r.until(URL).group(1)

    def look():
        bad = []
        pp = list(paths)
        if tool == "next":   # and the scripts the page names
            s, t = get(base + "/p3"); pp += re.findall(r'src="(/_next/[^"]+)"', t)[:6]
        for p in pp:
            s, t = get(base + p)
            if s != 200 or (p.endswith(".js") and t.lstrip().startswith("<!")):
                bad.append((p, s, t[:40]))
        return bad
    if look():
        sys.exit(f"server alone is broken: {look()}")
    for i in range(n):
        x, hit = build(tool, a), 0
        while x.poll() is None:
            b = look()
            if b:
                hit += 1; ex.setdefault("during", b[:3])
            time.sleep(.02)
        c["build failed"] += x.code != 0
        c["rounds with missing files while the build ran"] += bool(hit)
        c["rounds still broken after the build"] += bool(look())
    r.stop()
    say(tool=tool, trial="build beside " + ("preview" if tool == "vite" else "start"), rounds=n, counts=dict(c), example=ex)


TRIALS = {
    "vite-build": lambda: (builds("vite", "two_folders"), builds("vite", "same_folder")),
    "vite-build-modes": lambda: builds("vite", "same_folder", second=("--mode", "staging"), tag="with two modes"),
    "vite-build-nolock": lambda: builds("vite", "same_folder", second=("--bypass-lock",), tag="second with --bypass-lock"),
    "vite-build-outdir-same-mode": lambda: builds("vite", "same_folder", envb={"OUT": "dist-b"}, tag="own outDir, same mode"),
    "vite-build-outdir": lambda: builds("vite", "same_folder", second=("--mode", "staging"), envb={"OUT": "dist-b"}, tag="with two modes, own outDir"),
    "vite-dev": lambda: (devs("vite", "two_folders"), devs("vite", "same_folder")),
    "vite-dev-fixed-port": lambda: devs("vite", "two_folders", port=ARGS.port, tag="--port N --strictPort"),
    "vite-dev-linked": lambda: devs("vite", "two_folders", linked=True, tag="node_modules is a link"),
    "vite-dev-linked-other": lambda: devs("vite", "two_folders", linked=True, other=True, tag="node_modules is a link, b imports other packages"),
    "vite-dev-linked-cachedir": lambda: devs("vite", "two_folders", linked=True, other=True, second_env={"CACHE": ".vite-b"}, tag="node_modules is a link, b imports other packages, own cacheDir"),
    "vite-beside": lambda: (dev_beside_build("vite"), serve_beside_build("vite")),
    "next-build": lambda: (builds("next", "two_folders"), builds("next", "same_folder")),
    "next-build-distdir": lambda: builds("next", "same_folder", envb={"OUT": ".next-b"}, tag="own distDir"),
    "next-dev": lambda: (devs("next", "two_folders"), devs("next", "same_folder")),
    "next-dev-fixed-port": lambda: devs("next", "two_folders", port=ARGS.port, tag="-p N"),
    "next-beside": lambda: (dev_beside_build("next"), serve_beside_build("next")),
    "webpack-build": lambda: (builds("webpack", "two_folders"), builds("webpack", "same_folder")),
    "webpack-build-modes": lambda: builds("webpack", "same_folder", second=("--mode", "development"), tag="production beside development"),
    "webpack-build-outdir": lambda: builds("webpack", "same_folder", second=("--mode", "development"), envb={"OUT": "dist-b"}, tag="production beside development, own output.path"),
    "webpack-dev": lambda: (devs("webpack", "two_folders"), devs("webpack", "same_folder")),
    "webpack-dev-base-port": lambda: devs("webpack", "two_folders", second_env={"WEBPACK_DEV_SERVER_BASE_PORT": str(ARGS.port + 5)}, tag="own WEBPACK_DEV_SERVER_BASE_PORT"),
    "webpack-dev-fixed-port": lambda: devs("webpack", "two_folders", port=ARGS.port, tag="--port N"),
    "webpack-beside": lambda: dev_beside_build("webpack"),
    "tsup-build": lambda: (builds("tsup", "two_folders"), builds("tsup", "same_folder")),
    "tsup-build-outdir": lambda: builds("tsup", "same_folder", envb={"OUT": "dist-b"}, tag="own outDir"),
}


def main():
    global W, ARGS
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("trials", nargs="*"); ap.add_argument("--work", default="two-at-once-js-build")
    ap.add_argument("--install", action="store_true"); ap.add_argument("--rounds", type=int, default=20); ap.add_argument("--port", type=int, default=8710)
    ap.add_argument("--first", type=int, default=0, help="number of the first round, to go on in a second call")
    ARGS = ap.parse_args()
    W = pathlib.Path(ARGS.work).resolve()
    if W.exists() and any(W.iterdir()) and not (W / MARK).is_file():
        sys.exit(f"{W} isn't empty and wasn't made by this script")
    W.mkdir(parents=True, exist_ok=True); (W / MARK).touch()
    if ARGS.install:
        for t, pk in TOOLS.items():
            d = W / "base" / t; d.mkdir(parents=True, exist_ok=True)
            w(d / "package.json", json.dumps({"name": "t-" + t, "private": True, "version": "1.0.0", **({"type": "module"} if t in ("vite", "tsup") else {})}))
            subprocess.run(["npm", "install", "--no-audit", "--no-fund", *pk], cwd=d, check=True)
    if not ARGS.trials and not ARGS.install:
        print("trials:", " ".join(TRIALS))
    for t in ARGS.trials:
        t0 = time.time()
        try:
            TRIALS[t]()
        except (Exception, SystemExit) as e:   # go on with the next trial
            print(f"# {t} stopped: {type(e).__name__}: {e}", file=sys.stderr)
        print(f"# {t}: {time.time() - t0:.0f} s", file=sys.stderr, flush=True)


if __name__ == "__main__":
    main()
