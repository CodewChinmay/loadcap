#!/usr/bin/env python3
"""What happens when a JavaScript package manager runs twice at the same time?

    python3 js-install-together.py --rounds 10 [--only npm,pnpm] [--case two_warm,same_fresh]
    python3 js-install-together.py --list

Needs Python 3.9+, Node 22+ with npm, and a network for the first run. Everything lies in one new
temporary folder (or --base DIR, which must be new or made by this script): the tools, their homes and
caches, the projects, and a small caching mirror of registry.npmjs.org on 127.0.0.1 (--port), so that
the registry is asked for every file only once. Only things below that folder are ever deleted.

One line of JSON per round goes to <base>/results.jsonl, a summary to the screen.
A "bad" round: a command failed, or its result differs from the same command run alone.
"""
import argparse, hashlib, http.server, json, os, random, re, shutil, signal, subprocess, sys, tempfile, threading, time
import urllib.error, urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VERSIONS = {"npm": "npm@12.2.3", "pnpm": "pnpm@12.31.0", "yarn": "@yarnpkg/cli-dist@4.19.0",
            "bun": "bun@1.5.0", "corepack": "corepack@0.37.0"}
DEPS = {"axios": "1.23.0", "date-fns": "4.4.0", "eslint": "10.17.0", "express": "5.3.0", "jest": "30.5.2",
        "lodash": "4.18.1", "react": "19.3.1", "react-dom": "19.3.1", "rxjs": "7.8.2", "typescript": "7.1.2",
        "vite": "8.4.6", "webpack": "5.114.5", "webpack-cli": "8.0.0", "zod": "4.6.7"}
LOCK = {"npm": "package-lock.json", "pnpm": "pnpm-lock.yaml", "yarn": "yarn.lock", "yarn-pnp": "yarn.lock", "bun": "bun.lock"}
MARK = ".js-install-together"
# files that hold a time, a pid or a path and so differ between two correct runs
VOLATILE = re.compile(r"(^|/)(\.modules\.yaml|\.yarn-state\.yml|\.package-lock\.json|\.pnpm-workspace-state[^/]*|\.package-map\.json|\.bun-tag[^/]*)$|^\.cache(/|$)")

ap = argparse.ArgumentParser()
ap.add_argument("--rounds", type=int, default=10)
ap.add_argument("--base")
ap.add_argument("--port", type=int, default=8700)
ap.add_argument("--only", default="npm,pnpm,yarn,yarn-pnp,bun,corepack")
ap.add_argument("--case", default="")
ap.add_argument("--seed", type=int, default=1)
ap.add_argument("--list", action="store_true")
ap.add_argument("--tag", default="", help="a word stored with each result")
ap.add_argument("--set", action="append", default=[], help="extra environment NAME=VALUE for the tools, e.g. to try a setting")
ap.add_argument("--use", action="append", default=[], help="another version, e.g. npm=npm@11.21.3")
A = ap.parse_args()
VERSIONS.update(x.split("=", 1) for x in A.use)

BASE = None


def inside(p):
    p = Path(p)
    real = p.parent.resolve() / p.name
    if BASE is None or not (BASE / MARK).is_file() or BASE not in real.parents:
        sys.exit(f"refusing to touch {p}: not below the folder this script made")
    return real


def wipe(p):
    p = inside(p)
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.exists():
        for _ in range(5):
            shutil.rmtree(p, ignore_errors=True)
            if not p.exists():
                return
            subprocess.run(["chmod", "-R", "u+w", str(p)])


# ---------------------------------------------------------------- the mirror
class Mirror(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    locks, guard = {}, threading.Lock()

    def log_message(self, *a):
        pass

    def do_POST(self):          # audit and the like: not needed here
        self.rfile.read(int(self.headers.get("content-length") or 0))
        self.answer(404, b"{}", "application/json")

    do_PUT = do_POST

    def answer(self, code, body, kind):
        try:
            self.send_response(code)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            self.close_connection = True

    def do_GET(self):
        slim = "install-v1" in (self.headers.get("accept") or "")
        key = hashlib.sha256(f"{self.path} {slim}".encode()).hexdigest()
        f = BASE / "mirror" / key
        with Mirror.guard:
            lock = Mirror.locks.setdefault(key, threading.Lock())
        with lock:
            if not f.exists():
                q = urllib.request.Request("https://registry.npmjs.org" + self.path, headers={"accept":
                    "application/vnd.npm.install-v1+json" if slim else "application/json, */*"})
                for attempt in range(4):
                    try:
                        with urllib.request.urlopen(q, timeout=60) as r:
                            body = r.read()
                        break
                    except urllib.error.HTTPError as e:
                        return self.answer(e.code, b"{}", "application/json")
                    except OSError:
                        time.sleep(1 + attempt)
                else:
                    return self.answer(502, b"{}", "application/json")
                t = f.with_suffix(".part")
                t.write_bytes(body)
                t.rename(f)
        body = f.read_bytes()
        if self.path.split("?")[0].endswith(".tgz"):
            return self.answer(200, body, "application/octet-stream")
        here = f"http://127.0.0.1:{A.port}/".encode()
        self.answer(200, body.replace(b"https://registry.npmjs.org/", here),
                    "application/vnd.npm.install-v1+json" if slim else "application/json")


# ---------------------------------------------------------------- the tools
def tool(name, *args):
    t = {n: BASE / "tools" / (n + "-" + v.rsplit("@", 1)[1]) for n, v in VERSIONS.items()}
    if name == "npm":
        return ["node", str(t["npm"] / "node_modules/npm/bin/npm-cli.js"), *args]
    if name == "npx":
        return ["node", str(t["npm"] / "node_modules/npm/bin/npx-cli.js"), *args]
    if name == "pnpm":
        exe = [p for p in (t["pnpm"] / "node_modules/@pnpm").glob("exe.*/pnpm")]
        return [str(exe[0]), *args]
    if name in ("yarn", "yarn-pnp"):
        return ["node", str(t["yarn"] / "node_modules/@yarnpkg/cli-dist/bin/yarn.js"), *args]
    if name == "bun":
        return [str(t["bun"] / "node_modules/bun/bin/bun.exe"), *args]
    if name == "corepack":
        return ["node", str(t["corepack"] / "node_modules/corepack/dist/corepack.js"), *args]
    raise KeyError(name)


def setup():
    for name, spec in VERSIONS.items():
        d = BASE / "tools" / (name + "-" + spec.rsplit("@", 1)[1])
        if (d / "node_modules").is_dir():
            continue
        d.mkdir(parents=True)
        # bun and pnpm put their program in place with an install script: allowed for these two by name
        (d / "package.json").write_text(json.dumps({"private": True, "allowScripts": {"bun": True, "pnpm": True}}))
        subprocess.run(["npm", "install", "--no-audit", "--no-fund", "--registry=https://registry.npmjs.org/", spec],
                       cwd=d, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def new_home(p):
    """An empty home: every cache and store of the tools is below it, at its default place."""
    wipe(p)
    p.mkdir(parents=True)
    r = f"http://127.0.0.1:{A.port}/"
    (p / ".npmrc").write_text(f"registry={r}\naudit=false\nfund=false\nupdate-notifier=false\n")
    (p / ".yarnrc.yml").write_text(f'npmRegistryServer: "{r}"\nunsafeHttpWhitelist: ["127.0.0.1"]\nenableTelemetry: false\n')
    return p


def env(home):
    e = {"HOME": str(home), "PATH": os.environ["PATH"], "TMPDIR": str(BASE / "t"), "LANG": "en_US.UTF-8", "NO_COLOR": "1",
         "COREPACK_NPM_REGISTRY": f"http://127.0.0.1:{A.port}", "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0", "COREPACK_INTEGRITY_KEYS": "0",
         "YARN_ENABLE_IMMUTABLE_INSTALLS": "false", "npm_config_registry": f"http://127.0.0.1:{A.port}/", "NODE_USE_SYSTEM_CA": "0"}
    e.update(x.split("=", 1) for x in A.set)
    return e


def project(p, name, lock=None):
    p.mkdir(parents=True)
    pkg = {"name": "together", "version": "1.0.0", "private": True, "scripts": {"test": "jest --ci --maxWorkers=1"}, "dependencies": DEPS,
           "jest": {"testEnvironment": "node", "testPathIgnorePatterns": ["/node_modules/"]}}
    (p / "package.json").write_text(json.dumps(pkg, indent=2) + "\n")
    if name.startswith("yarn"):
        (p / ".yarnrc.yml").write_text(f"nodeLinker: {'pnp' if name == 'yarn-pnp' else 'node-modules'}\n")
        (p / "yarn.lock").write_text("")
    if name == "pnpm":        # pnpm ends with 1 as long as nobody has decided about build scripts
        (p / "pnpm-workspace.yaml").write_text('allowBuilds:\n  "@parcel/watcher": false\n')
    (p / "test").mkdir()
    for i, d in enumerate(["lodash", "express", "axios", "zod", "react-dom/server", "date-fns", "rxjs", "webpack", "react", "lodash/fp"] * 4):
        (p / f"test/{i}.test.js").write_text(f"test('{d}', () => {{ expect(Object.keys(require('{d}')).length).toBeGreaterThan(3) }})\n")
    if lock:
        shutil.copy(lock / "package.json", p / "package.json")
        shutil.copy(lock / LOCK[name], p / LOCK[name])
    return p


def tree(root):
    """path -> what is there, for everything a later build would read"""
    out, files = {}, []
    tops = [root / "node_modules", root / ".pnp.cjs"]
    for top in tops:
        if top.is_file():
            files.append(top)
        for d, dirs, names in os.walk(top):
            for n in dirs + names:
                f = Path(d, n)
                rel = str(f.relative_to(root))
                if VOLATILE.search(rel) or VOLATILE.search(rel.replace("node_modules/", "", 1)):
                    continue
                if f.is_symlink():
                    out[rel] = "-> " + os.readlink(f).replace("/cold/", "/home/").replace(str(root), "ROOT")
                elif n in names:
                    files.append(f)

    def h(f):
        try:
            data = f.read_bytes().replace(b"/cold/", b"/home/")     # .pnp.cjs and pnpm's shims name the cache's folder
            data = data.replace(str(root).encode(), b"ROOT")        # second, because the folder "c" is the beginning of "cold"
            return str(f.relative_to(root)), hashlib.blake2b(data, digest_size=8).hexdigest()
        except OSError as e:
            return str(f.relative_to(root)), repr(e)
    with ThreadPoolExecutor(2) as ex:
        out.update(ex.map(h, files))
    return out


def differ(want, got):
    miss = [k for k in want if k not in got]
    more = [k for k in got if k not in want]
    other = [k for k in want if k in got and want[k] != got[k]]
    if miss or more or other:
        return {"missing": len(miss), "extra": len(more), "changed": len(other), "e.g.": (miss + other + more)[:4], "extra files": more[:12]}
    return None


# ---------------------------------------------------------------- running
def stop(pid, r):
    """after two minutes: the command (not yet waited for, so the number is still its own) and what it started"""
    r["stopped after 120 s"] = True
    os.killpg(pid, signal.SIGKILL)


def start(cmd, cwd, home, log, delay=0.0, more=None):
    """Runs in a thread; returns a dict that is filled when the command has ended."""
    r = {"cmd": " ".join(Path(c).name if c.startswith("/") else c for c in cmd)}

    def go():
        time.sleep(delay)
        t = time.time()
        with open(log, "wb") as f:
            p = subprocess.Popen(cmd, cwd=cwd, env={**env(home), **(more or {})}, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
            timer = threading.Timer(120, stop, [p.pid, r])
            timer.start()
            _, status, ru = os.wait4(p.pid, 0)
            timer.cancel()
            p.returncode = os.waitstatus_to_exitcode(status)
        r.update(pid=p.pid, code=p.returncode, s=round(time.time() - t, 2), cpu=round(ru.ru_utime + ru.ru_stime, 2),
                 mb=round(ru.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)))
        text = Path(log).read_text(errors="replace").replace(str(BASE), "BASE")
        if p.returncode:
            r["out"] = text[-1500:]
        hint = [x.strip()[:200] for x in text.splitlines() if re.search(r"\block(ed|ing)?\b(?!file)|waiting|another|in use|busy|retry", x, re.I)]
        if hint:
            r["hints"] = hint[:3]
    r["thread"] = threading.Thread(target=go)
    r["thread"].start()
    return r


def finish(*runs):
    for r in runs:
        r.pop("thread").join()
    return list(runs)


def write(rec):
    rec["tag"] = A.tag
    with open(BASE / "results.jsonl", "a") as f:
        f.write(json.dumps(rec) + "\n")
    bad = "bad " if rec["bad"] else "good"
    say = "" if not rec["bad"] else " | " + str(rec.get("why"))[:260]
    print(f"{rec['tool']:9}{rec['case']:16}{rec['round']:>3} {bad} " + " ".join(f"{r['code']}/{r['s']}s" for r in rec["runs"]) + say, flush=True)


INSTALL = {"npm": ["install"], "pnpm": ["install"], "yarn": ["install"], "yarn-pnp": ["install"], "bun": ["install"]}
CLEAN = {"npm": ["ci"], "pnpm": ["ci"], "yarn": ["install", "--immutable"], "yarn-pnp": ["install", "--immutable"],
         "bun": ["install", "--frozen-lockfile"]}
ADD = {"npm": ["install"], "pnpm": ["add"], "yarn": ["add"], "yarn-pnp": ["add"], "bun": ["add"]}
PRUNE = {"npm": ["cache", "clean", "--force"], "pnpm": ["store", "prune"], "yarn": ["cache", "clean", "--all"], "yarn-pnp": ["cache", "clean", "--all"],
         "bun": ["pm", "cache", "rm"]}


class Bench:
    def __init__(self, name):
        self.name, self.dir = name, BASE / "work" / name
        self.home, self.lock, self.rand = self.dir / "home", self.dir / "lock", random.Random(A.seed)
        self.log = self.dir / "logs"
        self.n = 0

    def prepare(self):
        """the lockfile, a warm cache, and what a correct result looks like"""
        wipe(self.dir)
        self.log.mkdir(parents=True)
        new_home(self.home)
        p = project(self.dir / "first", self.name)
        r, = finish(start(tool(self.name, *INSTALL[self.name]), p, self.home, self.log / "first"))
        if r["code"]:
            sys.exit(f"{self.name}: the first install failed: {r}")
        self.lock.mkdir()
        shutil.copy(p / "package.json", self.lock)
        shutil.copy(p / LOCK[self.name], self.lock)
        wipe(p)
        times, trees = [], []
        for _ in range(3):
            p = self.fresh("one")
            r, = finish(start(tool(self.name, *INSTALL[self.name]), p, self.home, self.log / "alone"))
            times.append(r)
            trees.append(tree(p))
            t, = finish(start(tool(self.name, "run", "test"), p, self.home, self.log / "test"))
            if t["code"]:
                sys.exit(f"{self.name}: the test alone fails: {t}")
        self.want, self.alone = trees[0], sorted(x["s"] for x in times)[1]
        d = [differ(trees[0], t) for t in trees[1:]]
        print(f"{self.name}: alone {[x['s'] for x in times]} s, {[x['mb'] for x in times]} MB, {len(self.want)} files; same result each time: {d == [None, None]} {d if any(d) else ''}", flush=True)

    def fresh(self, name):
        wipe(self.dir / name)
        return project(self.dir / name, self.name, self.lock)

    def ready(self, name):
        p = self.fresh(name)
        r, = finish(start(tool(self.name, *INSTALL[self.name]), p, self.home, self.log / "ready"))
        assert r["code"] == 0, r
        return p

    def offset(self, i, span=None):
        """half of the rounds start together, half at a random moment of the first one"""
        return 0.0 if i % 2 == 0 else round(self.rand.uniform(0, span or self.alone), 2)

    def judge(self, case, i, runs, folders, extra=None, want=None, repair=True):
        why, after = [], []
        for r in runs:
            if r["code"]:
                line = [x for x in r["out"].splitlines() if re.search(r"\berr(or)?\b|\bE[A-Z]{4,}|fail|panic|not found", x, re.I) and " warn " not in x] or r["out"].splitlines() or ["(nothing printed)"]
                why.append(f"{r['cmd']} -> {r['code']}: {line[0].strip()[:200]}")
        for f in dict.fromkeys(folders):
            d = differ(want or self.want, tree(f))
            if d:
                why.append({"result differs": d, "although both succeeded": not any(r["code"] for r in runs)})
                if repair:
                    r, = finish(start(tool(self.name, *INSTALL[self.name]), f, self.home, self.log / "repair"))
                    left = differ(want or self.want, tree(f))
                    x = {"next install alone": r["code"], "repaired": left is None}
                    if left:
                        t, = finish(start(tool(self.name, "run", "test"), f, self.home, self.log / "t"))
                        c, = finish(start(tool(self.name, *CLEAN[self.name]), f, self.home, self.log / "repair"))
                        x.update({"still wrong": left, "tests then": t["code"], "clean install after that": c["code"],
                                  "repaired by it": differ(want or self.want, tree(f)) is None})
                    after.append(x)
        why += extra or []
        rec = {"tool": self.name, "case": case, "round": i, "runs": runs, "bad": bool(why), "why": why, "after": after}
        write(rec)
        return rec

    # ---- the cases
    def two_warm(self, i):
        "the same project in two folders, cache already filled"
        a, b, o = self.fresh("a"), self.fresh("b"), self.offset(i)
        c = tool(self.name, *INSTALL[self.name])
        self.judge("two_warm", i, finish(start(c, a, self.home, self.log / "a"), start(c, b, self.home, self.log / "b", o)), [a, b])

    def two_after(self, i):
        "the same, one after the other (to compare the time)"
        a, b = self.fresh("a"), self.fresh("b")
        c = tool(self.name, *INSTALL[self.name])
        t = time.time()
        r = finish(start(c, a, self.home, self.log / "a")) + finish(start(c, b, self.home, self.log / "b"))
        self.judge("two_after", i, r, [a, b])

    def one_cold(self, i):
        "one install alone with an empty cache (to know what does not come from the second one)"
        h, a = new_home(self.dir / "cold"), self.fresh("a")
        self.judge("one_cold", i, finish(start(tool(self.name, *INSTALL[self.name]), a, h, self.log / "a")) * 2, [a])

    def two_cold(self, i):
        "the same project in two folders, both begin with an empty cache"
        h, a, b, o = new_home(self.dir / "cold"), self.fresh("a"), self.fresh("b"), self.offset(i)
        c = tool(self.name, *INSTALL[self.name])
        r = finish(start(c, a, h, self.log / "a"), start(c, b, h, self.log / "b", o))
        # the cache must be good afterwards: a third folder from it
        third = self.fresh("c")
        x, = finish(start(c, third, h, self.log / "c"))
        d = differ(self.want, tree(third))
        extra = [{"a third install from that cache": x["code"], "differs": d}] if x["code"] or d else []
        t, = finish(start(tool(self.name, "run", "test"), b, h, self.log / "t"))
        if t["code"]: extra.append({"the tests in the second folder": t["code"]})
        self.judge("two_cold", i, r, [a, b], extra)

    def same_fresh(self, i):
        "one folder without node_modules, two installs"
        a, o = self.fresh("a"), self.offset(i)
        c = tool(self.name, *INSTALL[self.name])
        self.judge("same_fresh", i, finish(start(c, a, self.home, self.log / "a"), start(c, a, self.home, self.log / "b", o)), [a])

    def same_clean(self, i):
        "one folder with node_modules, two clean or frozen installs (npm ci)"
        a, o = self.ready("a"), self.offset(i)
        c = tool(self.name, *CLEAN[self.name])
        self.judge("same_clean", i, finish(start(c, a, self.home, self.log / "a"), start(c, a, self.home, self.log / "b", o)), [a])

    def add_locked(self, i):
        "the same, each command behind a lock file (lockf on a Mac, flock on Linux)"
        lock = next(([shutil.which(x), *y] for x, y in (("flock", []), ("lockf", ["-k"])) if shutil.which(x)), None)
        if lock: self.same_add(i, lock + [str(self.dir / "install.lock")], "add_locked")

    def same_add(self, i, before=(), case="same_add"):
        "one folder, two different packages are added"
        a, o = self.ready("a"), self.offset(i, 0.5)
        c = [*before, *tool(self.name, *ADD[self.name])]
        r = finish(start(c + ["is-odd@3.0.1"], a, self.home, self.log / "a"), start(c + ["ms@2.1.3"], a, self.home, self.log / "b", o))
        text = (a / "package.json").read_text()
        try:
            have = json.loads(text)["dependencies"]
        except ValueError as e:
            return write({"tool": self.name, "case": case, "round": i, "offset": o, "runs": r, "bad": True, "after": [],
                          "why": [{"package.json is not valid JSON any more": str(e), "its end": text[-60:], "although both succeeded": not any(x["code"] for x in r)}]})
        lost = [x for x in ("is-odd", "ms") if x not in have]
        lock = (a / LOCK[self.name]).read_text()
        nolock = [x for x in ("is-odd", "ms") if x in have and not re.search(rf"(^|[\s\"'/]){x}@?\"?[@:]", lock, re.M)]
        nofile = [] if self.name == "yarn-pnp" else [x for x in ("is-odd", "ms") if x in have and not (a / "node_modules" / x / "package.json").exists()]
        why = []
        if any(x["code"] for x in r):
            why += [f"{x['cmd']} -> {x['code']}: {x['out'].strip().splitlines()[0][:200] if x['out'].strip() else ''}" for x in r if x["code"]]
        if lost: why.append({"missing in package.json": lost, "although both succeeded": not any(x["code"] for x in r)})
        if nolock: why.append({"in package.json but not in the lockfile": nolock})
        if nofile: why.append({"in package.json but not in node_modules": nofile})
        write({"tool": self.name, "case": case, "round": i, "offset": o, "runs": r, "bad": bool(why), "why": why, "after": []})

    def test_beside(self, i, cmd, case):
        a = self.ready("a")
        o = round(self.rand.uniform(0.1, 1.5), 2)       # even rounds: the test is first; odd rounds: the install is first
        t = start(tool(self.name, "run", "test"), a, self.home, self.log / "t", o * (i % 2))
        r = start(tool(self.name, *cmd), a, self.home, self.log / "a", o * (1 - i % 2))
        self.judge(case, i, finish(t, r), [a])

    def test_install(self, i):
        "tests run while an install with nothing to do runs in the same folder"
        self.test_beside(i, INSTALL[self.name], "test_install")

    def test_clean(self, i):
        "tests run while a clean install (npm ci) runs in the same folder"
        self.test_beside(i, CLEAN[self.name], "test_clean")

    def prune_beside(self, i):
        "the cache or store is cleaned while another folder installs"
        a = self.fresh("a")
        r = finish(start(tool(self.name, *INSTALL[self.name]), a, self.home, self.log / "a"),
                   start(tool(self.name, *PRUNE[self.name]), self.fresh("b"), self.home, self.log / "b", round(self.rand.uniform(0, self.alone), 2)))
        self.judge("prune_beside", i, r, [a])
        x = self.fresh("c")     # fill the cache again
        finish(start(tool(self.name, *INSTALL[self.name]), x, self.home, self.log / "c"))

    def x_cold(self, i):
        "npx / pnpm dlx / yarn dlx / bunx: the same package twice, not in the cache yet"
        h, a = new_home(self.dir / "cold"), self.fresh("a")
        c = {"npm": tool("npx", "-y"), "pnpm": tool("pnpm", "dlx"), "yarn": tool("yarn", "dlx", "-q"), "yarn-pnp": tool("yarn-pnp", "dlx", "-q"),
             "bun": tool("bun", "x")}[self.name] + ["cowsay@1.6.0", "hello"]
        o = 0.0 if i % 2 == 0 else round(self.rand.uniform(0, 1), 2)
        logs = [self.log / "a", self.log / "b"]
        r = finish(start(c, a, h, logs[0]), start(c, a, h, logs[1], o))
        why = [f"-> {x['code']}: " + " / ".join(x["out"].strip().splitlines()[:3])[:300] for x in r if x["code"]]
        why += ["said nothing" for l, x in zip(logs, r) if not x["code"] and "hello" not in l.read_text(errors="replace")]
        again, = finish(start(c, a, h, self.log / "c"))
        if again["code"]: why.append({"the next run alone": again["code"], "out": again["out"][:300]})
        write({"tool": self.name, "case": "x_cold", "round": i, "offset": o, "runs": r, "bad": bool(why), "why": why, "after": []})

    def global_two(self, i):
        "two different packages are installed globally at the same time"
        h, a = new_home(self.dir / "cold"), self.fresh("a")
        c = {"npm": tool("npm", "install", "-g", "--prefix", str(h / "prefix")), "pnpm": tool("pnpm", "add", "-g"), "bun": tool("bun", "add", "-g")}.get(self.name)
        if not c: return
        more = {"PNPM_HOME": str(h / "pnpm-home"), "PATH": f"{h}/pnpm-home:{h}/pnpm-home/bin:{os.environ['PATH']}"}
        o = 0.0 if i % 2 == 0 else round(self.rand.uniform(0, 0.6), 2)
        r = finish(start(c + ["cowsay@1.6.0"], a, h, self.log / "a", 0, more), start(c + ["semver@7.7.2"], a, h, self.log / "b", o, more))
        bins = [d for d in (h / "prefix/bin", h / "pnpm-home/bin", h / "pnpm-home", h / ".bun/bin") if d.is_dir()]
        why = [f"-> {x['code']}: " + " / ".join(x["out"].strip().splitlines()[:3])[:300] for x in r if x["code"]]
        for b, arg in (("cowsay", "x"), ("semver", "1.2.3")):
            f = next((d / b for d in bins if (d / b).exists()), None)
            ok = f and subprocess.run([str(f), arg], env={**env(h), **more}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
            if not ok: why.append(f"{b} is not usable afterwards")
        ls = subprocess.run((tool("npm", "ls", "-g", "--prefix", str(h / "prefix")) if self.name == "npm" else tool("pnpm", "ls", "-g") if self.name == "pnpm" else tool("bun", "pm", "ls", "-g")),
                            env={**env(h), **more}, cwd=a, capture_output=True, text=True).stdout
        gone = [b for b in ("cowsay", "semver") if b not in ls]
        if gone: why.append({"not in the list of global packages": gone})
        write({"tool": self.name, "case": "global_two", "round": i, "offset": o, "runs": r, "bad": bool(why), "why": why, "after": []})


CASES = ["two_warm", "two_after", "one_cold", "two_cold", "same_fresh", "same_clean", "same_add", "add_locked", "test_install", "test_clean", "prune_beside", "x_cold", "global_two"]


def corepack(rounds):
    d = BASE / "work" / "corepack"
    wipe(d)
    (d / "logs").mkdir(parents=True)
    rand = random.Random(A.seed)
    for case, two in (("pnpm_cold", ["pnpm@10.34.10"] * 2), ("yarn_cold", ["yarn@4.17.0"] * 2), ("two_versions", ["pnpm@10.34.10", "pnpm@9.15.9"])):
        if A.case and case not in A.case.split(","): continue
        for i in range(rounds):
            h = new_home(d / "home")
            cs = [tool("corepack", x, "--version") for x in two]
            o = 0.0 if i % 2 == 0 else round(rand.uniform(0, 1), 2)
            (d / "empty").mkdir(exist_ok=True)
            r = finish(start(cs[0], d / "empty", h, d / "logs/a"), start(cs[1], d / "empty", h, d / "logs/b", o))
            again, = finish(start(cs[0], d / "empty", h, d / "logs/c"))
            why = [f"-> {x['code']}: " + " / ".join(x["out"].strip().splitlines()[:4])[:300] for x in r if x["code"]]
            for f, x, w in ((d / "logs/a", r[0], two[0]), (d / "logs/b", r[1], two[1])):
                if not x["code"] and w.split("@")[1] not in f.read_text(errors="replace"): why.append("wrong version: " + f.read_text(errors="replace")[:100])
            if again["code"]: why.append({"the next run alone": again["code"], "out": again["out"][:300]})
            left = [str(p.relative_to(h)) for p in h.rglob("corepack-*") if p.is_dir()]
            write({"tool": "corepack", "case": case, "round": i, "offset": o, "runs": r, "bad": bool(why), "why": why, "after": left})


def main():
    global BASE
    if A.list:
        for c in CASES: print(f"{c:14}{getattr(Bench, c).__doc__}")
        return
    if A.base:
        b = Path(A.base).resolve()
        if b.exists() and any(b.iterdir()) and not (b / MARK).is_file():
            sys.exit(f"{b} is not empty and not made by this script")
        b.mkdir(parents=True, exist_ok=True)
    else:
        b = Path(tempfile.mkdtemp(prefix="js-install-")).resolve()
    (b / MARK).touch()
    BASE = b
    for d in ("mirror", "t", "tools"): (b / d).mkdir(exist_ok=True)
    print("folder:", b, flush=True)
    setup()
    http.server.ThreadingHTTPServer.request_queue_size = 256
    http.server.ThreadingHTTPServer.daemon_threads = True
    http.server.ThreadingHTTPServer.handle_error = lambda *a: None      # a client that hangs up is no fault
    s = http.server.ThreadingHTTPServer(("127.0.0.1", A.port), Mirror)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    for name in A.only.split(","):
        if name == "corepack":
            corepack(A.rounds)
            continue
        x = Bench(name)
        x.prepare()
        for c in CASES:
            if A.case and c not in A.case.split(","): continue
            for i in range(A.rounds): getattr(x, c)(i)
    rows = {}
    for l in open(b / "results.jsonl"):
        r = json.loads(l)
        rows.setdefault((r["tool"], r["case"], r["tag"]), []).append(r)
    print(f"\n{'tool':10}{'case':16}{'tag':10}{'rounds':>6}{'bad':>5}  median seconds of each")
    for (t, c, g), rs in rows.items():
        med = [sorted(r["runs"][k]["s"] for r in rs)[len(rs) // 2] for k in (0, 1)]
        print(f"{t:10}{c:16}{g:10}{len(rs):6}{sum(r['bad'] for r in rs):5}  {med}")


main()
