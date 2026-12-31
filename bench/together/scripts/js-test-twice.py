#!/usr/bin/env python3
"""What happens when a JavaScript test runner runs twice at the same time?

    python3 js-test-twice.py --tool jest|vitest|mocha|node [--rounds 20] [--only same_folder,same_coverage]
                             [--install DIR] [--port 8720] [--out results.json]

Needs Node 24 and Python 3.9+, no other package. Everything happens in a new temporary
folder that the script makes itself and removes at the end (it carries a marker file and
is never removed without it). The npm packages are installed there, or taken from --install DIR
(a folder with package.json, package-lock.json and node_modules). TMPDIR of the test runs is
inside that folder too, so your own caches are not touched.

The tests mostly wait instead of computing (0.2 s per file, 24 files, 2 workers), so that the numbers show
the tool and not a full processor. Each round starts two runs, the second 0, 0.4, 0.9 or 1.6 seconds after the first, and compares
exit code, number of passed and failed tests and coverage with what the same command gives alone.
"""
import argparse, json, os, re, shutil, statistics, subprocess, sys, tempfile, threading, time

FILES, PER_FILE, WAIT_MS = 24, 5, 200          # half of the files are first-*, half second-*
STAGGER = [0.0, 0.4, 0.9, 1.6]
PACKAGES = ["jest", "vitest", "@vitest/coverage-v8", "mocha", "c8", "nyc"]

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--tool", required=True, choices=["jest", "vitest", "mocha", "node"])
ap.add_argument("--rounds", type=int, default=20)
ap.add_argument("--only", default="")
ap.add_argument("--install", default="")
ap.add_argument("--port", type=int, default=8720)
ap.add_argument("--out", default="")
a = ap.parse_args()
T = a.tool
TOP = os.path.realpath(tempfile.mkdtemp(prefix="twice-"))
MARK = os.path.join(TOP, ".made-by-js-test-twice")
open(MARK, "w").close()
TMP = os.path.join(TOP, "tmp"); LOGS = os.path.join(TOP, "logs")
os.mkdir(TMP); os.mkdir(LOGS)


def remove(path):
    """Delete only inside the folder this script made."""
    path = os.path.realpath(path)
    if not os.path.isfile(MARK) or not path.startswith(TOP + os.sep):
        sys.exit("refusing to delete " + path)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    elif os.path.exists(path):
        os.unlink(path)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


env = {k: v for k, v in os.environ.items() if k not in ("CI", "NODE_OPTIONS", "NODE_V8_COVERAGE", "FORCE_COLOR")}
env.update(TMPDIR=TMP + "/", NO_COLOR="1", TEST_PORT=str(a.port))

if a.install:
    INST = os.path.realpath(a.install)
else:
    INST = os.path.join(TOP, "install")
    write(INST + "/package.json", '{"name":"twice","version":"1.0.0","private":true}')
    subprocess.run(["npm", "install", "--no-audit", "--no-fund"] + PACKAGES, cwd=INST, env=env, check=True)

ESM = T == "vitest"
IMPORT = {
    "jest": "const eq = (a, b) => expect(a).toBe(b);",
    "vitest": 'import { test, expect } from "vitest"; const eq = (a, b) => expect(a).toBe(b);',
    "mocha": 'const eq = require("node:assert").strictEqual; const test = it;',
    "node": 'const eq = require("node:assert").strictEqual; const test = require("node:test");',
}[T]
WORKER = {"jest": "JEST_WORKER_ID", "vitest": "VITEST_POOL_ID", "mocha": "MOCHA_WORKER_ID", "node": "NODE_TEST_WORKER_ID"}[T]


def imp(name, frm):
    return f'import {name} from "{frm}";' if ESM else f'const {name} = require("{frm}");'


def sources(d, stamp, bad):
    """Same file names in every folder, other contents: a mixed-up cache shows as a failing test."""
    exp = "export default" if ESM else "module.exports ="
    for i in range(FILES):
        write(f"{d}/src/mod{i:02}.js", f"""const stamp = "{stamp}";
function used(ms) {{
  let n = ms; const cell = new Int32Array(new SharedArrayBuffer(4));
  while (n > 0) {{ Atomics.wait(cell, 0, 0, 10); n -= 10; }}
  return stamp;
}}
function unused(x) {{
  if (x) return 1;
  return 2;
}}
{exp} {{ used, unused }};
""")
    write(f"{d}/stamp.txt", stamp)
    write(f"{d}/src/flag.js", f'{exp} "{"bad" if bad else "ok"}";\n')


def project(d):
    os.makedirs(d)
    shutil.copy(INST + "/package.json", d); shutil.copy(INST + "/package-lock.json", d)
    subprocess.run(["cp", "-R", INST + "/node_modules", d + "/node_modules"], check=True)
    write(d + "/jest.config.js", "module.exports = { testMatch: ['**/*.test.js'], collectCoverageFrom: ['src/mod*.js'] };")
    write(d + "/vitest.config.mjs", 'export default { test: { coverage: { provider: "v8", include: ["src/mod*.js"], reporter: ["text-summary", "json-summary"] } } };')
    head = IMPORT + "\n" + imp("fs", "node:fs") + "\n"
    for i in range(FILES):
        half = "first" if i < FILES // 2 else "second"
        body = head + imp("m", f"../src/mod{i:02}.js") + "\n" + imp("flag", "../src/flag.js") + "\n"
        for k in range(PER_FILE):
            body += f'test("m{i} {k}", () => {{ eq(m.used({WAIT_MS // PER_FILE}), fs.readFileSync("stamp.txt", "utf8")); }});\n'
        if i == 5:
            body += 'test("flag", () => { eq(flag, "ok"); });\n'
        write(f"{d}/unit/{half}-{i:02}.test.js", body)
    # "one database per worker": a file named after the worker id, emptied, filled, counted
    for i in range(8):
        write(f"{d}/dbtests/db{i}.test.js", head + imp("os", "node:os") + f"""
const db = os.tmpdir() + "/testdb_" + process.env.{WORKER};
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
for (let k = 0; k < 4; k++) test("db {i} " + k, async () => {{
  fs.writeFileSync(db, "");
  for (let n = 0; n < 5; n++) {{ fs.appendFileSync(db, "row\\n"); await wait(15); }}
  eq(fs.readFileSync(db, "utf8").split("\\n").length - 1, 5);
}});
""")
    # "one port per worker": base + worker id
    for i in range(8):
        write(f"{d}/porttests/port{i}.test.js", head + imp("net", "node:net") + f"""
const port = process.env.TEST_PORT === "0" ? 0 : Number(process.env.TEST_PORT) + Number(process.env.{WORKER});
test("port {i}", async () => {{
  const s = net.createServer();
  await new Promise((ok, no) => {{ s.once("error", no); s.listen(port, "127.0.0.1", ok); }});
  await new Promise((r) => setTimeout(r, 300));
  await new Promise((r) => s.close(r));
  eq(1, 1);
}});
""")
    if T in ("jest", "vitest", "node"):
        for i in range(8):
            if T == "node":
                s = "".join(f'test("snap {i} {k}", (t) => {{ t.assert.snapshot({{ n: {k}, text: "x".repeat(2000) }}); }});\n' for k in range(20))
            else:
                s = "".join(f'test("snap {i} {k}", () => {{ expect({{ n: {k}, text: "x".repeat(2000) }}).toMatchSnapshot(); }});\n' for k in range(20))
            write(f"{d}/snaptests/snap{i}.test.js", head + s)


def cmd(d, what="unit", cov=False, extra=()):
    b = d + "/node_modules/.bin/"
    if T == "jest":
        c = [b + "jest", what, "--maxWorkers=2"] + (["--coverage", "--coverageReporters=text-summary", "--coverageReporters=json-summary"] if cov else [])
    elif T == "vitest":
        c = [b + "vitest", "run", what, "--maxWorkers=2"] + (["--coverage"] if cov else [])
    elif T == "mocha":
        dirname, _, start = what.partition("/")
        c = [b + "mocha", "--parallel", "--jobs", "2", f"{dirname}/{start}*.test.js"]
        if cov:
            c = [b + "c8", "--include", "src/mod*.js", "--all", "--reporter", "text-summary"] + c
            if cov == "nyc":
                c = [b + "nyc", "--include", "src/mod*.js", "--all", "--reporter", "text-summary"] + c[c.index(b + "mocha"):]
    else:
        dirname, _, start = what.partition("/")
        c = ["node", "--test", "--test-concurrency=2", "--test-reporter=spec"]
        if cov:
            c += ["--experimental-test-coverage", "--test-coverage-include=src/mod*.js"]
        c += list(extra) + [f"{dirname}/{start}*.test.js"]
        return c
    return c + list(extra)


count = 0


def start(c, d, e=None):
    global count
    count += 1
    log = f"{LOGS}/{count:05}.log"
    r = {"log": log, "cmd": " ".join(os.path.basename(x) if x.startswith(TOP) else x for x in c)}

    def go():
        t = time.time()
        with open(log, "w") as f:
            p = subprocess.Popen(c, cwd=d, env=dict(env, **(e or {})), stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            timer = threading.Timer(180, p.kill); timer.start()
            _, status, ru = os.wait4(p.pid, 0)
            timer.cancel()
            p.returncode = os.waitstatus_to_exitcode(status)
        r.update(code=p.returncode, s=round(time.time() - t, 2), cpu=round(ru.ru_utime + ru.ru_stime, 2),
                 rss_mb=round(ru.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)))
        r.update(parse(open(log, errors="replace").read()))
    r["thread"] = threading.Thread(target=go); r["thread"].start()
    return r


def finish(*runs):
    for r in runs:
        r.pop("thread").join()
    return runs


def parse(t):
    def num(rx):
        m = re.findall(rx, t, re.M)
        return int(m[-1]) if m else 0
    if T == "jest":
        line = (re.findall(r"^Tests: .*$", t, re.M) or [""])[-1]
        g = lambda w: int((re.findall(r"(\d+) " + w, line) or [0])[0])
        out = dict(passed=g("passed"), failed=g("failed"))
    elif T == "vitest":
        line = (re.findall(r"^\s*Tests  .*$", t, re.M) or [""])[-1]
        g = lambda w: int((re.findall(r"(\d+) " + w, line) or [0])[0])
        out = dict(passed=g("passed"), failed=g("failed"))
    elif T == "mocha":
        out = dict(passed=num(r"^\s*(\d+) passing"), failed=num(r"^\s*(\d+) failing"))
    else:
        out = dict(passed=num(r"^ℹ pass (\d+)"), failed=num(r"^ℹ fail (\d+)"))
    m = re.findall(r"^Statements\s*:\s*([\d.]+|Unknown)%", t, re.M) or re.findall(r"^ℹ all files\s*\|\s*([\d.]+)", t, re.M)
    out["cov"] = m[-1] if m else None
    return out


def key(r):
    return (r["code"], r["passed"], r["failed"], r["cov"])


results = {}


def judge(name, note, rounds):
    """rounds: list of [(run, expected key), ...]"""
    bad = [i for i, rs in enumerate(rounds) if any(key(r) != exp for r, exp in rs)]
    silent = sum(1 for rs in rounds if any(r["code"] == 0 and key(r) != exp for r, exp in rs))
    kinds, sample = {}, {}
    for rs in rounds:
        for r, exp in rs:
            if key(r) != exp:
                k = f"expected code/passed/failed/coverage {exp}, got {key(r)}"
                kinds[k] = kinds.get(k, 0) + 1
                sample.setdefault(k, open(r["log"], errors="replace").read()[-3500:])
    results[name] = dict(note=note, rounds=len(rounds), bad=len(bad), exit0_but_wrong=silent, kinds=kinds, sample=dict(list(sample.items())[:4]),
                         seconds=round(statistics.median(r["s"] for rs in rounds for r, _ in rs), 2),
                         cpu_seconds=round(statistics.median(r["cpu"] for rs in rounds for r, _ in rs), 2),
                         biggest_process_mb=max(r["rss_mb"] for rs in rounds for r, _ in rs))
    v = results[name]
    print(f"{T} {name}: {v['bad']} of {v['rounds']} rounds bad ({silent} with exit code 0); median {v['seconds']} s, {v['cpu_seconds']} s cpu", flush=True)
    for k, n in kinds.items():
        print("     ", n, "x", k, flush=True)
    if a.out:
        with open(a.out, "w") as f:
            json.dump(results, f, indent=1)


only = set(x for x in a.only.split(",") if x)
want = lambda n: not only or n in only
A, B = TOP + "/one", TOP + "/two"
project(A); project(B)
ALL = FILES * PER_FILE
HALF = ALL // 2


def alone(d, *x, **k):
    return finish(start(cmd(d, *x, **k), d))[0]


def pair(i, c1, d1, c2, d2, e1=None, e2=None):
    r1 = start(c1, d1, e1); time.sleep(STAGGER[i % 4]); r2 = start(c2, d2, e2)
    return finish(r1, r2)


try:
    sources(A, "a", False); sources(B, "b", False)
    first = alone(A)
    if key(first) != (0, ALL + 1, 0, None):
        sys.exit("a run alone is not green: %s\n%s" % (key(first), open(first["log"]).read()[-3000:]))
    if want("alone"):
        rs = []
        for i in range(5):
            sources(A, f"a{i:03}", False); rs.append([(alone(A), (0, ALL + 1, 0, None))])
        judge("alone", "one run, nothing beside it", rs)

    for name, cold in (("two_folders", False), ("two_folders_cold", True)):
        if not want(name): continue
        rs = []
        for i in range(a.rounds):
            # every round changes all sources; every second round the second folder has a failing test
            red = i % 2 == 1
            sources(A, f"a{i:03}", False); sources(B, f"b{i:03}", red)
            if cold:
                for x in os.listdir(TMP): remove(f"{TMP}/{x}")
                for d in (A, B):
                    for x in (".cache", ".vitest-cache", ".vite"): remove(f"{d}/node_modules/{x}")
            r1, r2 = pair(i, cmd(A), A, cmd(B), B)
            rs.append([(r1, (0, ALL + 1, 0, None)), (r2, (1, ALL, 1, None) if red else (0, ALL + 1, 0, None))])
        judge(name, "two copies of the project, same file names, other contents" + (", empty caches" if cold else ""), rs)

    for name, cold in (("same_folder", False), ("same_folder_cold", True)):
        if not want(name): continue
        rs = []
        for i in range(a.rounds):
            red = i % 2 == 1
            sources(A, f"s{i:03}", red)
            if cold:
                for x in os.listdir(TMP): remove(f"{TMP}/{x}")
                for x in (".cache", ".vitest-cache", ".vite"): remove(f"{A}/node_modules/{x}")
            exp = (1, ALL, 1, None) if red else (0, ALL + 1, 0, None)
            r1, r2 = pair(i, cmd(A), A, cmd(A), A)
            rs.append([(r1, exp), (r2, exp)])
        judge(name, "the same command twice in one folder" + (", empty caches" if cold else ""), rs)

    sources(A, "cov", False); sources(B, "cov", False)
    for cov in ((True, "nyc") if T == "mocha" else (True,)):
        tail = "_nyc" if cov == "nyc" else ""
        names = [n + tail for n in ("two_folders_coverage", "same_coverage", "same_coverage_halves", "same_coverage_halves_own_dir", "after_coverage")]
        if not any(want(n) for n in names): continue
        full = key(alone(A, cov=cov)); h1 = key(alone(A, "unit/first", cov=cov)); h2 = key(alone(A, "unit/second", cov=cov))
        print("   alone with coverage: all", full, "first half", h1, "second half", h2, flush=True)
        if want(names[0]):
            judge(names[0], "coverage in two folders", [[(r, full) for r in pair(i, cmd(A, cov=cov), A, cmd(B, cov=cov), B)] for i in range(a.rounds)])
        if want(names[1]):
            judge(names[1], "coverage, same tests, one folder", [[(r, full) for r in pair(i, cmd(A, cov=cov), A, cmd(A, cov=cov), A)] for i in range(a.rounds)])
        c1, c2 = cmd(A, "unit/first", cov=cov), cmd(A, "unit/second", cov=cov)
        if want(names[2]):
            judge(names[2], "coverage, one folder, one run has the first half of the tests, the other the second half",
                  [[(r, h) for r, h in zip(pair(i, c1, A, c2, A), (h1, h2))] for i in range(a.rounds)])
        if want(names[3]):
            def own(c, n):
                o = {"jest": [f"--coverageDirectory=cov-{n}"], "vitest": [f"--coverage.reportsDirectory=cov-{n}"], "node": []}
                if T != "mocha": return c[:-1] + o[T] + c[-1:] if T == "node" else c + o[T]
                k = 1
                return c[:k] + (["--temp-dir", f".nyc-{n}", "--report-dir", f"cov-{n}"] if cov == "nyc" else ["--reports-dir", f"cov-{n}"]) + c[k:]
            judge(names[3], "the same with an own coverage folder for each run",
                  [[(r, h) for r, h in zip(pair(i, own(c1, 1), A, own(c2, 2), A), (h1, h2))] for i in range(a.rounds)])
        if want(names[4]):
            judge(names[4], "one run alone afterwards", [[(alone(A, cov=cov), full)]])

    if want("worker_db"):
        ok = (0, 32, 0, None)
        judge("worker_db_alone", f"tests with one database file per worker ({WORKER}), alone", [[(alone(A, "dbtests"), ok)] for _ in range(5)])
        judge("worker_db", "the same in two folders at once: both runs count their workers from the same number",
              [[(r, ok) for r in pair(i, cmd(A, "dbtests"), A, cmd(B, "dbtests"), B)] for i in range(a.rounds)])
        t1, t2 = TOP + "/tmp1", TOP + "/tmp2"
        os.makedirs(t1, exist_ok=True); os.makedirs(t2, exist_ok=True)
        judge("worker_db_own_name", "the same, each run with a database place of its own (here: own TMPDIR)",
              [[(r, ok) for r in pair(i, cmd(A, "dbtests"), A, cmd(B, "dbtests"), B, {"TMPDIR": t1}, {"TMPDIR": t2})] for i in range(a.rounds)])
    if want("worker_port"):
        ok = (0, 8, 0, None)
        judge("worker_port_alone", f"tests with one port per worker (base + {WORKER}), alone", [[(alone(A, "porttests"), ok)] for _ in range(5)])
        judge("worker_port", "the same in two folders at once",
              [[(r, ok) for r in pair(i, cmd(A, "porttests"), A, cmd(B, "porttests"), B)] for i in range(a.rounds)])
        judge("worker_port_zero", "the same with port 0 (the system picks a free one)",
              [[(r, ok) for r in pair(i, cmd(A, "porttests"), A, cmd(B, "porttests"), B, {"TEST_PORT": "0"}, {"TEST_PORT": "0"})] for i in range(a.rounds)])

    if want("snapshots") and T != "mocha":
        up = ("--test-update-snapshots",) if T == "node" else ()

        def snaps():
            base = A + "/snaptests"; out = {}
            for dp, _, fs in os.walk(base):
                for f in fs:
                    if f.endswith((".snap", ".snapshot")):
                        out[os.path.relpath(dp + "/" + f, base)] = open(dp + "/" + f).read()
            return out

        def nosnaps():
            remove(A + "/snaptests/__snapshots__")
            for f in os.listdir(A + "/snaptests"):
                if f.endswith(".snapshot"): remove(A + "/snaptests/" + f)
        nosnaps(); r = alone(A, "snaptests", extra=up); good = snaps(); ok = key(r)
        print("   snapshots alone:", ok, len(good), "files", flush=True)
        rs, broken = [], 0
        for i in range(a.rounds):
            nosnaps()
            rs.append([(r, ok) for r in pair(0, cmd(A, "snaptests", extra=up), A, cmd(A, "snaptests", extra=up), A)])
            broken += snaps() != good
        judge("snapshots_new", "both runs write the same new snapshots in one folder", rs)
        results["snapshots_new"]["snapshot_files_wrong_afterwards"] = broken
        print("      snapshot files wrong afterwards:", broken, flush=True)
        # one run rewrites the snapshots (-u) while the other only reads them
        upd = {"jest": ("-u",), "vitest": ("-u",), "node": up}[T]
        rs, broken = [], 0
        for i in range(a.rounds):
            for f, t in good.items(): write(f"{A}/snaptests/{f}", t)
            # the old snapshots of half of the files are out of date in one entry
            for f in list(good)[::2]: write(f"{A}/snaptests/{f}", good[f].replace("x" * 2000, "y" * 2000, 1))
            r1, r2 = pair(0, cmd(A, "snaptests", extra=upd), A, cmd(A, "snaptests", extra=("--ci",) if T == "jest" else ()), A)
            rs.append([(r1, ok), (r2, ok)]); broken += snaps() != good
        judge("snapshots_update_beside", "update beside a normal run: the normal run passes or fails depending on who comes first", rs)
        results["snapshots_update_beside"]["snapshot_files_wrong_afterwards"] = broken
        print("      snapshot files wrong afterwards:", broken, flush=True)

    if want("clear_cache") and T in ("jest", "vitest"):
        rs = []
        for i in range(a.rounds):
            sources(A, f"c{i:03}", False)
            other = B if T == "jest" else A
            r1 = start(cmd(A), A)
            stop = time.time() + 2.5; n = 0
            while time.time() < stop:
                p = subprocess.run([other + "/node_modules/.bin/" + T, "--clearCache"], cwd=other, env=env, capture_output=True, text=True); n += 1
            finish(r1); rs.append([(r1, (0, ALL + 1, 0, None))])
        judge("clear_cache", f"--clearCache again and again {'in another folder' if T == 'jest' else 'in the same folder'} during the first seconds of a run", rs)
        results["clear_cache"]["last_clear_says"] = (p.stdout + p.stderr)[-400:].replace(TOP, "<temp>")

    for name, npm in (("npm_ci", ["npm", "ci"]), ("npm_install", ["npm", "install"])):
        if not want(name): continue
        rs = []; codes = []; says = ""
        for i in range(min(a.rounds, 12)):
            sources(A, f"n{i:03}", False)
            if i: # a complete node_modules again, whatever the round before left
                remove(A + "/node_modules"); subprocess.run(["cp", "-R", INST + "/node_modules", A + "/node_modules"], check=True)
            r1 = start(cmd(A), A); time.sleep(0.5 + STAGGER[i % 4])
            p = subprocess.run(npm + ["--prefer-offline", "--no-audit", "--no-fund"], cwd=A, env=env, capture_output=True, text=True)
            codes.append(p.returncode); finish(r1)
            if p.returncode: says = (p.stdout + p.stderr)[:1500].replace(TOP, "<temp>")
            rs.append([(r1, (0, ALL + 1, 0, None))])
        judge(name, " ".join(npm) + " in the same folder while the tests run", rs)
        results[name].update(npm_exit_codes=codes, npm_says=says); print("      npm exit codes", codes, flush=True)

    if want("nested"):
        N = TOP + "/nested"; os.makedirs(N); os.symlink(INST + "/node_modules", N + "/node_modules")
        head = IMPORT + "\n"
        for place in ("", ".claude/worktrees/x/", ".worktrees/x/", "worktrees/x/"):
            write(f"{N}/{place}package.json", '{"name":"nested","version":"1.0.0"}')
            write(f"{N}/{place}test/{'main' if not place else place.split('/')[0].strip('.')}.test.js", head + f'test("in {place or "main"}", () => {{ eq(1, {1 if not place else 2}); }});\n')
        table = {}

        def look(label, c, cwd=N):
            r = finish(start(c, cwd))[0]; t = open(r["log"], errors="replace").read()
            table[label] = dict(cmd=r["cmd"], code=r["code"], passed=r["passed"], failed=r["failed"],
                                ran=[p for p in ("main", ".claude/worktrees/x/", ".worktrees/x/", " worktrees/x/") if f"in {p.strip()}" in t], tail=t[-900:].replace(TOP, "<temp>"))
            print("   nested:", label, {k: v for k, v in table[label].items() if k != "tail"}, flush=True)
        b = INST + "/node_modules/.bin/"
        X = f"{N}/.claude/worktrees/x"
        os.symlink(INST + "/node_modules", X + "/node_modules")
        if T == "jest":
            look("plain", [b + "jest", "--verbose"])
            look("ignore pattern", [b + "jest", "--verbose", "--testPathIgnorePatterns", "/node_modules/", "/\\.claude/", "worktrees/", "--modulePathIgnorePatterns", "/\\.claude/", "worktrees/"])
            look("the same ignore pattern, started inside .claude/worktrees/x", [b + "jest", "--verbose", "--testPathIgnorePatterns", "/node_modules/", "/\\.claude/"], X)
            look("<rootDir> ignore pattern, main folder", [b + "jest", "--verbose", "--testPathIgnorePatterns", "/node_modules/", "<rootDir>/.claude/", "<rootDir>/.worktrees/", "<rootDir>/worktrees/", "--modulePathIgnorePatterns", "<rootDir>/.claude/", "<rootDir>/.worktrees/", "<rootDir>/worktrees/"])
            look("<rootDir> ignore pattern, inside the worktree", [b + "jest", "--verbose", "--testPathIgnorePatterns", "/node_modules/", "<rootDir>/.claude/"], X)
        elif T == "vitest":
            look("plain", [b + "vitest", "run", "--reporter=verbose"])
            look("exclude", [b + "vitest", "run", "--reporter=verbose", "--exclude", "**/.claude/**", "--exclude", "**/.worktrees/**", "--exclude", "worktrees/**"])
            look("the same exclude, started inside .claude/worktrees/x", [b + "vitest", "run", "--reporter=verbose", "--exclude", "**/.claude/**"], X)
        elif T == "mocha":
            look("plain", [b + "mocha"])
            look("glob **/*.test.js", [b + "mocha", "**/*.test.js"])
            look("glob with ignore", [b + "mocha", "**/*.test.js", "--ignore", "**/.claude/**", "--ignore", "**/.worktrees/**", "--ignore", "worktrees/**", "--ignore", "**/node_modules/**"])
        else:
            look("plain", ["node", "--test"])
            look("glob test/", ["node", "--test", "test/**/*.test.js"])
        results["nested"] = table
        if a.out:
            json.dump(results, open(a.out, "w"), indent=1)
finally:
    if a.out:
        with open(a.out, "w") as f:
            f.write(json.dumps(results, indent=1).replace(TOP, "<temp>").replace(INST, "<install>"))
    if os.path.isfile(MARK) and os.path.basename(TOP).startswith("twice-"):
        shutil.rmtree(TOP, ignore_errors=True)
