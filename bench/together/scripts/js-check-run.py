#!/usr/bin/env python3
"""What happens when a JavaScript checking tool runs twice at once?

    python3 js-check-run.py WORKDIR [--rounds 10] [case ...]

WORKDIR must not exist yet, or must have been made by this script (it holds a marker file);
only folders below it are ever deleted. Needs Python 3.9+, Node 24 with npm, and git. The script
installs the pinned tools below into WORKDIR/tools and gives every program a HOME in WORKDIR/home.
Without a case it runs all of them. One line of JSON per case goes to WORKDIR/results.jsonl.
"""
import argparse, hashlib, json, os, random, re, shutil, statistics, subprocess, sys, threading, time
from pathlib import Path

TOOLS = {
    "ts": ["typescript@7.1.2"],
    "ts6": ["typescript@6.0.3"],
    "lint": ["eslint@10.17.0", "@eslint/js@10.0.1", "prettier@3.10.3", "@biomejs/biome@2.6.12"],
    "turbo": ["turbo@2.11.18"],
    "nx": ["nx@24.2.1"],
}
MARK = ".js-check-run"
CASES = {}
random.seed(7)


def case(f):
    CASES[f.__name__] = f
    return f


# ---------------------------------------------------------------- helpers
def setup(work):
    global W, ENV
    W = Path(work).resolve()
    if W.exists() and any(W.iterdir()) and not (W / MARK).exists():
        sys.exit(f"{W} is not empty and was not made by this script")
    W.mkdir(parents=True, exist_ok=True)
    (W / MARK).touch()
    (W / "home").mkdir(exist_ok=True)
    ENV = dict(os.environ, HOME=str(W / "home"), CI="", NO_COLOR="1", DO_NOT_TRACK="1", TURBO_TELEMETRY_DISABLED="1",
               NX_NO_CLOUD="true", NX_TUI="false", NX_INTERACTIVE="false", GOMAXPROCS="2",
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com",
               GIT_CONFIG_GLOBAL=os.devnull, npm_config_cache=str(W / "home/.npm"))
    ENV.pop("CI")
    for name, packages in TOOLS.items():
        d = W / "tools" / name
        if not (d / "node_modules/.bin").exists():
            d.mkdir(parents=True, exist_ok=True)
            (d / "package.json").write_text('{"private":true}')
            subprocess.run(["npm", "install", "--no-audit", "--no-fund", *packages], cwd=d, env=ENV, check=True)


def tool(group, name):
    return str(W / "tools" / group / "node_modules/.bin" / name)


def fresh(name):
    """An empty folder below WORKDIR/p; an older one of the same name is deleted."""
    p = W / "p" / name
    assert (W / MARK).exists() and p.parent == W / "p" and name and "/" not in name and not name.startswith(".")
    if p.exists():
        shutil.rmtree(p)
    p.mkdir(parents=True)
    return p


def wipe(p):
    """Delete one file or folder strictly below WORKDIR/p."""
    p = Path(p)
    assert (W / "p") in p.parent.resolve().parents and p.name not in ("", ".", "..")
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.exists():
        shutil.rmtree(p)


def together(*jobs):
    """Each job: (argv, cwd[, seconds to wait before the start]). Returns one dict per job."""
    out = [None] * len(jobs)

    def go(i, argv, cwd, delay=0.0):
        time.sleep(delay)
        log = W / f"out-{i}"
        with open(log, "wb") as f:
            t = time.time()
            p = subprocess.Popen(argv, cwd=cwd, env=ENV, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            _, status, use = os.wait4(p.pid, 0)
            p.returncode = os.waitstatus_to_exitcode(status)
        rss = use.ru_maxrss / (1 if sys.platform == "darwin" else 1 / 1024)
        out[i] = dict(rc=p.returncode, s=time.time() - t, out=log.read_text(errors="replace"), mb=rss / 1e6)

    threads = [threading.Thread(target=go, args=(i, *j)) for i, j in enumerate(jobs)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return out


def alone(argv, cwd):
    return together((argv, cwd))[0]


def digest(folder, skip=("tsbuildinfo",)):
    h = hashlib.sha256()
    n = 0
    for p in sorted(Path(folder).rglob("*")):
        if p.is_file() and not p.name.endswith(skip):
            h.update(str(p.relative_to(folder)).encode() + b"\0" + p.read_bytes() + b"\0")
            n += 1
    return n, h.hexdigest()[:12]


def report(name, rounds, bad, note="", **more):
    row = dict(case=name, rounds=rounds, bad=len(bad), examples=bad[:3], note=note, **more)
    with open(W / "results.jsonl", "a") as f:
        f.write(json.dumps(row) + "\n")
    print(json.dumps(row, indent=1), flush=True)


def med(xs):
    return round(statistics.median(xs), 2)


# ---------------------------------------------------------------- TypeScript
def ts_module(i, n):
    deps = [j for j in (i // 2, i // 3) if 0 < i and j != i]
    imports = "".join(f'import {{ T{j}, f{j} }} from "./m{j}.js";\n' for j in sorted(set(deps)))
    uses = " + ".join([f"f{j}(x)" for j in sorted(set(deps))] or ["1"])
    fields = "".join(f"  a{k}: {{ [K in keyof typeof table{i}]?: `${{K}}-{k}` }};\n" for k in range(12))
    table = ", ".join(f"k{k}: {k}" for k in range(40))
    fns = "".join(f"export function g{i}_{k}<A extends {{ v: number }}>(a: A, b: Partial<T{i}>): A & {{ w: string }} "
                  f"{{ return {{ ...a, w: String(b.a{k % 12}) + '{'x' * 40}' }}; }}\n" for k in range(25))
    return (f"{imports}export const table{i} = {{ {table} }} as const;\nexport interface T{i} {{\n{fields}}}\n"
            f"export const version{i} = 'v1';\n{fns}export function f{i}(x: number): number {{ return x + {uses}; }}\n")


def ts_project(name, n=1500, build=False):
    p = fresh(name)
    base = {"strict": True, "target": "es2022", "module": "nodenext", "declaration": True, "types": [], "skipLibCheck": True}
    if not build:
        (p / "src").mkdir()
        for i in range(n):
            (p / f"src/m{i}.ts").write_text(ts_module(i, n))
        (p / "package.json").write_text('{"type":"module","private":true}')
        (p / "tsconfig.json").write_text(json.dumps({"compilerOptions": {**base, "incremental": True, "rootDir": "src", "outDir": "dist"}, "include": ["src"]}))
        return p
    (p / "package.json").write_text('{"type":"module","private":true}')
    for part, refs in (("lib", []), ("app1", ["lib"]), ("app2", ["lib"])):
        (p / part / "src").mkdir(parents=True)
        (p / part / "tsconfig.json").write_text(json.dumps({
            "compilerOptions": {**base, "composite": True, "rootDir": "src", "outDir": "dist"},
            "include": ["src"], "references": [{"path": f"../{r}"} for r in refs]}))
    for i in range(n):
        (p / f"lib/src/m{i}.ts").write_text(ts_module(i, n))
    for part in ("app1", "app2"):
        for i in range(n // 2):
            (p / f"{part}/src/u{i}.ts").write_text(
                f'import {{ f{i}, version{i} }} from "../../lib/dist/m{i}.js";\nexport const r{i}: number = f{i}(1);\nexport const s{i}: string = version{i};\n')
    (p / "tsconfig.json").write_text(json.dumps({"files": [], "references": [{"path": x} for x in ("lib", "app1", "app2")]}))
    return p


def ts_clean(p):
    for d in ("dist", "tsconfig.tsbuildinfo", "lib/dist", "app1/dist", "app2/dist", "lib/tsconfig.tsbuildinfo", "app1/tsconfig.tsbuildinfo", "app2/tsconfig.tsbuildinfo"):
        wipe(p / d)


def ts_two(name, rounds, build, folders, group="ts"):
    size = 500 if group == "ts6" else 1500
    a = ts_project(name + "-a", size, build)
    b = ts_project(name + "-b", size, build) if folders == 2 else a
    cmd = [tool(group, "tsc"), "-b"] if build else [tool(group, "tsc"), "-p", "."]
    one = alone(cmd, a)
    ref = digest(a)
    assert one["rc"] == 0, one["out"][:500]
    bad, secs, solo = [], [], []
    for r in range(rounds):
        ts_clean(a), ts_clean(b)
        solo.append(alone(cmd, a)["s"])
        ts_clean(a)
        t = time.time()
        x, y = together((cmd, a), (cmd, b, random.choice([0, 0, .1, .3, .6])))
        secs.append(time.time() - t)
        after = [digest(a) == ref, digest(b) == ref]
        again = [alone(cmd, a), alone(cmd, b)]
        if x["rc"] or y["rc"] or not all(after) or any(z["rc"] for z in again) or digest(a) != ref or digest(b) != ref:
            bad.append(dict(rc=[x["rc"], y["rc"]], right_after=after, next_rc=[z["rc"] for z in again], next_right=digest(a) == ref,
                            out=(x["out"] + y["out"])[:600]))
    report(name, rounds, bad, alone_s=med(solo), together_s=med(secs), mb=round(one["mb"]))


@case
def tsc_two_folders(n): ts_two("tsc_two_folders", n, False, 2)
@case
def tsc_same_folder(n): ts_two("tsc_same_folder", n, False, 1)
@case
def tscb_two_folders(n): ts_two("tscb_two_folders", n, True, 2)
@case
def tscb_same_folder(n): ts_two("tscb_same_folder", n, True, 1)
@case
def tsc6_same_folder(n): ts_two("tsc6_same_folder", n, False, 1, "ts6")
@case
def tscb6_same_folder(n): ts_two("tscb6_same_folder", n, True, 1, "ts6")


def ts_edit(name, rounds, group):
    """The first compiler starts, a source file changes, the second compiler starts."""
    p = ts_project(name, 500 if group == "ts6" else 1500)
    cmd = [tool(group, "tsc"), "-p", "."]
    full = alone(cmd, p)["s"]
    bad, wrong_now = [], 0
    src = p / "src/m499.ts"
    for r in range(rounds):
        new = f"r{r}"
        ts_clean(p)
        delay = random.uniform(.1, .9) * full
        done = []

        def edit():
            time.sleep(delay)
            src.write_text(re.sub(r"version499 = '\w+'", f"version499 = '{new}'", src.read_text()))
        t = threading.Thread(target=edit)
        t.start()
        x, y = together((cmd, p), (cmd, p, delay + .02))
        t.join()
        now = new in (p / "dist/m499.js").read_text()
        z = alone(cmd, p)
        later = new in (p / "dist/m499.js").read_text()
        wrong_now += not now
        if x["rc"] or y["rc"] or z["rc"] or not later:
            bad.append(dict(rc=[x["rc"], y["rc"], z["rc"]], delay=round(delay, 2), old_js_right_after=not now, old_js_after_another_run=not later,
                            out=(x["out"] + y["out"] + z["out"])[:300]))
    report(name, rounds, bad, "bad: old JavaScript stays although a third run alone says success", alone_s=round(full, 2), old_js_right_after_both=wrong_now)


@case
def tsc_edit_between(n): ts_edit("tsc_edit_between", n, "ts")
@case
def tsc6_edit_between(n): ts_edit("tsc6_edit_between", n, "ts6")


def ts_noemit(name, rounds, group):
    """A type error must be seen by tsc and by tsc --noEmit beside it, and by the next run; and then its repair."""
    p = ts_project(name)
    build, check = [tool(group, "tsc"), "-p", "."], [tool(group, "tsc"), "-p", ".", "--noEmit"]
    alone(build, p)
    ref = digest(p / "dist")
    bad = []
    f = p / "src/m250.ts"
    good = f.read_text()
    for r in range(rounds):
        f.write_text(good + "\nexport const wrong: number = 'text';\n")
        x, y = together((build, p), (check, p, random.choice([0, .1, .3])))
        z = alone(check, p)
        f.write_text(good)
        u, v = together((check, p), (build, p, random.choice([0, .1, .3])))
        w = alone(build, p)
        rcs = [bool(q["rc"]) for q in (x, y, z, u, v, w)]
        if rcs != [True] * 3 + [False] * 3 or digest(p / "dist") != ref:
            bad.append(dict(failed=rcs, dist_right=digest(p / "dist") == ref, out=(u["out"] + v["out"])[:300]))
    report(name, rounds, bad)


@case
def tsc_build_beside_noemit(n): ts_noemit("tsc_build_beside_noemit", n, "ts")


@case
def tsc_build_beside_reader(n):
    """Node starts a program from dist again and again while tsc writes dist anew."""
    p = ts_project("tsc_build_beside_reader")
    cmd = [tool("ts", "tsc"), "-p", "."]
    alone(cmd, p)
    code = "const m = await import('./dist/m499.js'); if (typeof m.f499(1) !== 'number') process.exit(3)"
    bad, starts = [], 0
    for r in range(n):
        for i in range(500):
            f = p / f"src/m{i}.ts"
            f.write_text(re.sub(r"= 'v\w*'", f"= 'v{r}'", f.read_text()))
        box = {}
        t = threading.Thread(target=lambda: box.update(alone_build(cmd, p)))
        t.start()
        fails = []
        while t.is_alive():
            q = subprocess.run(["node", "--input-type=module", "-e", code], cwd=p, env=ENV, capture_output=True, text=True)
            starts += 1
            if q.returncode:
                fails.append(next((x for x in q.stderr.splitlines() if "Error" in x), q.stderr[:200]))
        t.join()
        if fails or box["rc"]:
            bad.append(dict(failed_starts=len(fails), first=fails[:1], tsc=box["rc"]))
    report("tsc_build_beside_reader", n, bad, program_starts=starts)


@case
def tsc_half_written(n):
    """Read the files of dist all the time while tsc writes them anew: how often is one empty or cut?"""
    p = ts_project("tsc_half_written")
    cmd = [tool("ts", "tsc"), "-p", ".", "--incremental", "false"]
    alone(cmd, p)
    files = [p / f"dist/m{i}.js" for i in range(1500)]
    size = {f: f.stat().st_size for f in files}
    bad, reads = [], 0
    for r in range(n):
        box, cut = {}, 0
        t = threading.Thread(target=lambda: box.update(alone_build(cmd, p)))
        t.start()
        while t.is_alive():
            f = random.choice(files)
            cut += len(f.read_bytes()) != size[f]
            reads += 1
        t.join()
        if cut or box["rc"]:
            bad.append(dict(cut_reads=cut, tsc=box["rc"]))
    report("tsc_half_written", n, bad, reads=reads, cut=[b["cut_reads"] for b in bad])


@case
def tsc_build_and_swap(n):
    """The same as before, but tsc writes a new folder and the link dist is then moved over the old one."""
    p = ts_project("tsc_build_and_swap")
    code = "const m = await import('./dist/m499.js'); if (typeof m.f499(1) !== 'number') process.exit(3)"
    bad, starts = [], 0

    def build(r):
        q = alone_build([tool("ts", "tsc"), "-p", ".", "--outDir", f"build-{r}", "--incremental", "false"], p)
        (p / "next").symlink_to(f"build-{r}")
        os.replace(p / "next", p / "dist")
        return q
    build("start")
    for r in range(n):
        box = {}
        t = threading.Thread(target=lambda: box.update(build(r)))
        t.start()
        fails = 0
        while t.is_alive():
            fails += subprocess.run(["node", "--input-type=module", "-e", code], cwd=p, env=ENV, capture_output=True).returncode != 0
            starts += 1
        t.join()
        if fails or box["rc"]:
            bad.append(dict(failed_starts=fails, tsc=box["rc"]))
    report("tsc_build_and_swap", n, bad, program_starts=starts)


def alone_build(cmd, p):
    t = time.time()
    q = subprocess.run(cmd, cwd=p, env=ENV, capture_output=True, text=True)
    return dict(rc=q.returncode, s=time.time() - t, out=q.stdout + q.stderr)


# ---------------------------------------------------------------- ESLint, Prettier, Biome
def js_module(i, ugly=False):
    fns = []
    for k in range(40):
        fns.append(f"""export function f{i}_{k}(a, b) {{
  const list = [a, b, {k}].map((x) => x * {i + 1});
  if (list.length > {k}) {{
    return list.reduce((s, x) => s + x, 0);
  }}
  for (const x of list) {{
    if (x === a) return b;
  }}
  return {{ a, b, name: "n{k}", list }};
}}
""")
    text = "\n".join(fns)
    if ugly:
        text = text.replace("  const list", "  let list").replace("(a, b) {", "(a,b){").replace('"', "'")
    return text


def js_project(name, n=400, ugly=False, broken=()):
    p = fresh(name)
    for d in "ab":
        (p / "src" / d).mkdir(parents=True)
    for i in range(n):
        (p / "src" / "ab"[i % 2] / f"m{i}.js").write_text(js_module(i, ugly) + ("\nundefinedName();\n" if i in broken else ""))
    (p / "node_modules/@eslint").mkdir(parents=True)
    (p / "node_modules/@eslint/js").symlink_to(W / "tools/lint/node_modules/@eslint/js")
    (p / "package.json").write_text('{"type":"module","private":true}')
    (p / "eslint.config.js").write_text(
        'import js from "@eslint/js";\nexport default [js.configs.recommended, { rules: { "prefer-const": "error", "no-shadow": "error", complexity: "error" } }];\n')
    return p


ESL = lambda *a: [tool("lint", "eslint"), *a]
PRE = lambda *a: [tool("lint", "prettier"), *a]


def undefs(r):
    return len(re.findall(r"no-undef", r["out"]))


def eslint_two(name, rounds, folders):
    broken = (3, 100, 251)
    a = js_project(name + "-a", broken=broken)
    b = js_project(name + "-b", broken=broken) if folders == 2 else a
    cmd = ESL("--cache", "src")
    bad, solo, secs, torn, warm = [], [], [], 0, []
    for r in range(rounds):
        for p in {a, b}:
            wipe(p / ".eslintcache")
        one = alone(cmd, a)
        solo.append(one["s"])
        wipe(a / ".eslintcache")
        t = time.time()
        x, y = together((cmd, a), (cmd, b, random.choice([0, 0, .2])))
        secs.append(time.time() - t)
        again = [alone(cmd, a), alone(cmd, b)]
        warm.append(again[0]["s"])
        if [undefs(q) for q in (x, y, *again)] != [3] * 4 or any(q["rc"] != 1 for q in (x, y, *again)):
            bad.append(dict(rc=[q["rc"] for q in (x, y, *again)], found=[undefs(q) for q in (x, y, *again)], out=(x["out"] + y["out"])[-300:]))
    report(name, rounds, bad, alone_s=med(solo), together_s=med(secs), next_with_cache_s=med(warm), mb=round(one["mb"]))


@case
def eslint_two_folders(n): eslint_two("eslint_two_folders", n, 2)
@case
def eslint_same_folder(n): eslint_two("eslint_same_folder", n, 1)


@case
def eslint_two_halves(n):
    """eslint --cache src/a beside eslint --cache src/b: how many files does the one cache file know afterwards?"""
    p = js_project("eslint_two_halves")
    left, bad = [], []
    for sep in (False, True):
        for r in range(n):
            for f in p.glob(".eslintcache*"):
                wipe(f)
            wipe(p / "caches")
            loc = lambda d: ["--cache-location", f"caches/{d}"] if sep else []
            x, y = together((ESL("--cache", *loc("a"), "src/a"), p), (ESL("--cache", *loc("b"), "src/b"), p))
            files = [p / "caches/a", p / "caches/b"] if sep else [p / ".eslintcache"]
            known = len(set(re.findall(r"m\d+\.js", "".join(f.read_text() for f in files))))
            left.append((sep, known))
            if x["rc"] or y["rc"] or known < 400:
                bad.append(dict(own_cache_files=sep, known=known, rc=[x["rc"], y["rc"]]))
    report("eslint_two_halves", 2 * n, bad, "bad: fewer than 400 files in the cache; first half of the rounds one cache file, second half one each",
           known=[k for _, k in left])


def eslint_edit(name, rounds, *flags):
    """A file gets an error while ESLint runs. Does the next run report it?"""
    p = js_project(name)
    full = alone(ESL("src"), p)["s"]
    victims = [p / "src" / "ab"[i % 2] / f"m{i}.js" for i in range(400)]
    bad = []
    seen_first = 0
    for r in range(rounds):
        wipe(p / ".eslintcache")
        f = random.choice(victims)
        good = f.read_text()
        delay = random.uniform(.35, .85) * full
        t = threading.Timer(delay, lambda: f.write_text(good + "\nundefinedName();\n"))
        t.start()
        x = alone(ESL("--cache", *flags, "src"), p)
        t.join()
        y = alone(ESL("--cache", *flags, "src"), p)
        z = alone(ESL("src"), p)
        f.write_text(good)
        assert z["rc"] == 1 and undefs(z) == 1
        seen_first += x["rc"] == 1
        if y["rc"] != 1:
            bad.append(dict(edit_after_s=round(delay, 2), run_with_edit=x["rc"], next_run_with_cache=y["rc"], run_without_cache=z["rc"]))
    report(name, rounds, bad, "bad: the next run with the cache says clean, a run without the cache finds the error", alone_s=round(full, 2), error_seen_by_first_run=seen_first)


@case
def eslint_edit_metadata(n): eslint_edit("eslint_edit_metadata", n)
@case
def eslint_edit_content(n): eslint_edit("eslint_edit_content", n, "--cache-strategy", "content")
@case
def eslint_edit_workers(n): eslint_edit("eslint_edit_workers", n, "--concurrency", "2")


def prettier_two(name, rounds, folders, shared=False):
    broken = (3, 100, 251)
    a = js_project(name + "-a")
    b = js_project(name + "-b") if folders == 2 else a
    if shared:
        wipe(b / "node_modules")
        (b / "node_modules").symlink_to(a / "node_modules")
    for p in {a, b}:
        for i in broken:
            f = p / "src" / "ab"[i % 2] / f"m{i}.js"
            f.write_text(js_module(i, True))
    cmd = PRE("--check", "--cache", "src")
    cache = a / "node_modules/.cache"
    bad, solo, secs, warm, warmb = [], [], [], [], []
    for r in range(rounds):
        for p in {a, b}:
            wipe(p / "node_modules/.cache")
        one = alone(cmd, a)
        solo.append(one["s"])
        wipe(cache)
        t = time.time()
        x, y = together((cmd, a), (cmd, b, random.choice([0, 0, .2])))
        secs.append(time.time() - t)
        again = [alone(cmd, a), alone(cmd, b)]
        warm.append(again[0]["s"]), warmb.append(again[1]["s"])
        found = [len(re.findall(r"^\[warn\] src", q["out"], re.M)) for q in (x, y, *again)]
        if found != [3] * 4 or any(q["rc"] != 1 for q in (x, y, *again)):
            bad.append(dict(rc=[q["rc"] for q in (x, y, *again)], found=found, out=(x["out"] + y["out"])[-300:]))
    report(name, rounds, bad, alone_s=med(solo), together_s=med(secs), next_a_s=med(warm), next_b_s=med(warmb), mb=round(one["mb"]))


@case
def prettier_two_folders(n): prettier_two("prettier_two_folders", n, 2)
@case
def prettier_shared_node_modules(n): prettier_two("prettier_shared_node_modules", n, 2, True)
@case
def prettier_same_folder(n): prettier_two("prettier_same_folder", n, 1)


@case
def prettier_warm_same_folder(n):
    """Many short runs with a warm cache: does a half-written cache file hurt?"""
    p = js_project("prettier_warm_same_folder")
    cmd = PRE("--check", "--cache", "src")
    alone(cmd, p)
    bad = []
    for r in range(n * 5):
        rs = together(*[(cmd, p, random.uniform(0, .15)) for _ in range(4)])
        if any(q["rc"] for q in rs):
            bad.append(dict(rc=[q["rc"] for q in rs], out=[q["out"][-400:] for q in rs if q["rc"]][0]))
    report("prettier_warm_same_folder", n * 5, bad, "four runs at once per round")


@case
def prettier_edit(n):
    """An unformatted line is added to one large file while Prettier formats it. Does the next --check see it?"""
    p = fresh("prettier_edit")
    (p / "package.json").write_text('{"private":true}')
    (p / "node_modules").mkdir()
    good = "\n".join(js_module(i) for i in range(60))
    f = p / "big.js"
    bad = []
    f.write_text(good)
    full = alone(PRE("--check", "big.js"), p)["s"]
    for r in range(n):
        wipe(p / "node_modules/.cache")
        f.write_text(good)
        delay = random.uniform(.4, .9) * full
        t = threading.Timer(delay, lambda: f.write_text(good + "\nlet   ugly=1\n"))
        t.start()
        x = alone(PRE("--check", "--cache", "big.js"), p)
        t.join()
        y, z = alone(PRE("--check", "--cache", "big.js"), p), alone(PRE("--check", "big.js"), p)
        assert z["rc"] == 1
        if y["rc"] != 1:
            bad.append(dict(edit_after_s=round(delay, 2), run_with_edit=x["rc"], next_run_with_cache=y["rc"], run_without_cache=z["rc"]))
    report("prettier_edit", n, bad, "bad: the next --check --cache says formatted, a run without the cache does not", alone_s=round(full, 2))


def writers(name, rounds, one, two, checks, n=400):
    """Two commands that rewrite the same files."""
    p = js_project(name, n=n, ugly=True)
    ugly = {f: f.read_text() for f in (p / "src").rglob("*.js")}

    def reset():
        for f, text in ugly.items():
            f.write_text(text)
    alone(one, p), alone(two, p)
    want = digest(p / "src")
    for c in checks:
        assert alone(c, p)["rc"] == 0, (name, alone(c, p)["out"][-300:])
    bad = []
    for r in range(rounds):
        reset()
        x, y = together((one, p), (two, p, random.choice([0, .1, .4])))
        got = [alone(c, p) for c in checks]
        broken = sum(1 for f in ugly if len(f.read_text()) < 5000)
        if x["rc"] or y["rc"] or any(g["rc"] for g in got) or broken:
            bad.append(dict(rc=[x["rc"], y["rc"]], checks_after=[g["rc"] for g in got], cut_files=broken,
                            unformatted=len(re.findall(r"^\[warn\] src", got[-1]["out"], re.M)), out=(x["out"] if x["rc"] else y["out"] if y["rc"] else "")[-300:]))
    report(name, rounds, bad)


@case
def eslint_fix_beside_prettier_write(n):
    writers("eslint_fix_beside_prettier_write", n, ESL("--fix", "src"), PRE("--write", "src"), [ESL("src"), PRE("--check", "src")])
@case
def eslint_fix_twice(n):
    writers("eslint_fix_twice", n, ESL("--fix", "src"), ESL("--fix", "src"), [ESL("src")])
@case
def prettier_write_twice(n):
    writers("prettier_write_twice", n, PRE("--write", "src"), PRE("--write", "src"), [PRE("--check", "src")])


def biome(*a):
    return [tool("lint", "biome"), *a]


def biome_two(name, rounds, folders):
    projects = [js_project(name + "-a", n=3000, broken=(3, 100)), None]
    projects[1] = js_project(name + "-b", n=3000, broken=(3, 100)) if folders == 2 else projects[0]
    for p in set(projects):
        (p / "biome.json").write_text('{"formatter":{"indentStyle":"space"},"linter":{"rules":{"correctness":{"noUndeclaredVariables":"error"}}}}')
    cmd = biome("lint", "--max-diagnostics=none", "src")
    solo, secs, bad = [], [], []
    for r in range(rounds):
        one = alone(cmd, projects[0])
        solo.append(one["s"])
        t = time.time()
        x, y = together((cmd, projects[0]), (cmd, projects[1]))
        secs.append(time.time() - t)
        found = [len(re.findall(r"noUndeclaredVariables", q["out"])) for q in (one, x, y)]
        if len(set(found)) != 1 or not found[0] or any(q["rc"] != 1 for q in (one, x, y)):
            bad.append(dict(rc=[q["rc"] for q in (one, x, y)], found=found, out=x["out"][-300:]))
    report(name, rounds, bad, alone_s=med(solo), together_s=med(secs), mb=round(one["mb"]))


@case
def biome_two_folders(n): biome_two("biome_two_folders", n, 2)
@case
def biome_same_folder(n): biome_two("biome_same_folder", n, 1)
@case
def biome_write_twice(n):
    c = biome("format", "--write", "--indent-style=space", "src")
    writers("biome_write_twice", n, c, c, [biome("format", "--indent-style=space", "src")], n=2000)


# ---------------------------------------------------------------- Turborepo, Nx
BUILD = """import fs from "node:fs";
const name = JSON.parse(fs.readFileSync("package.json")).name, src = fs.readFileSync("src/index.js", "utf8");
const wait = (ms) => new Promise((r) => setTimeout(r, ms));
fs.appendFileSync(process.env.RUNLOG ?? "/dev/null", name + "\\n");
CLEAN
fs.mkdirSync("dist", { recursive: true });
await wait(200);
for (let i = 0; i < 300; i++) { fs.writeFileSync(`dist/f${i}.js`, `// ${name} ${i}\\n${src}`); if (i % 30 === 0) await wait(30); }
"""


def monorepo(name, kind, clean=True, n=8):
    p = fresh(name)
    root = {"name": "root", "private": True, "version": "1.0.0", "packageManager": "npm@11.19.1", "workspaces": ["packages/*"]}
    lock = {"name": "root", "version": "1.0.0", "lockfileVersion": 3, "requires": True, "packages": {"": {"name": "root", "version": "1.0.0", "workspaces": ["packages/*"]}}}
    for i in range(n):
        d = p / f"packages/p{i}"
        (d / "src").mkdir(parents=True)
        deps = {"p0": "1.0.0"} if i else {}
        (d / "package.json").write_text(json.dumps({"name": f"p{i}", "version": "1.0.0", "type": "module", "scripts": {"build": "node build.mjs", "test": "node test.mjs"}, "dependencies": deps}))
        (d / "src/index.js").write_text(f"export const n = {i};\n" + "// filler\n" * 400)
        (d / "build.mjs").write_text(BUILD.replace("CLEAN", 'fs.rmSync("dist", { recursive: true, force: true });' if clean else ""))
        (d / "test.mjs").write_text('import fs from "node:fs";\nfor (let i = 0; i < 300; i++) if (!fs.readFileSync(`dist/f${i}.js`, "utf8").includes("filler")) throw new Error("dist/f" + i + ".js is cut");\n')
        lock["packages"][f"packages/p{i}"] = {"name": f"p{i}", "version": "1.0.0", "dependencies": deps}
        lock["packages"][f"node_modules/p{i}"] = {"resolved": f"packages/p{i}", "link": True}
    (p / "package.json").write_text(json.dumps(root))
    (p / "package-lock.json").write_text(json.dumps(lock))
    (p / ".gitignore").write_text("node_modules\ndist\n.turbo\n.nx\n*.log\n")
    if kind == "turbo":
        (p / "turbo.json").write_text(json.dumps({"globalPassThroughEnv": ["RUNLOG"], "tasks": {"build": {"dependsOn": ["^build"], "outputs": ["dist/**"]}, "test": {"dependsOn": ["build"]}}}))
    else:
        (p / "nx.json").write_text(json.dumps({"analytics": False, "neverConnectToCloud": True, "targetDefaults": {
            "build": {"cache": True, "dependsOn": ["^build"], "outputs": ["{projectRoot}/dist"]}, "test": {"cache": True, "dependsOn": ["build"]}}}))
    git(p, "init", "-q", "-b", "main"), git(p, "add", "-A"), git(p, "commit", "-qm", f"start {name}")
    modules(p, kind)
    return p


def modules(p, kind):
    (p / "node_modules").mkdir(exist_ok=True)
    for x in (W / "tools" / kind / "node_modules").iterdir():
        if x.name != ".package-lock.json" and not (p / "node_modules" / x.name).exists():
            (p / "node_modules" / x.name).symlink_to(x)
    for d in (p / "packages").iterdir():
        if not (p / "node_modules" / d.name).exists():
            (p / "node_modules" / d.name).symlink_to(d)


def git(p, *a):
    subprocess.run(["git", *a], cwd=p, env=ENV, check=True, capture_output=True)


def worktree(p, kind):
    b = p.parent / (p.name + "-wt")
    if b.exists():
        shutil.rmtree(b)
        git(p, "worktree", "prune")
    git(p, "worktree", "add", "-q", "--detach", str(b))
    modules(b, kind)
    return b


def mono_cmd(kind, *tasks):
    if kind == "turbo":
        return [tool("turbo", "turbo"), "run", *tasks, "--concurrency=2", "--output-logs=errors-only"]
    return [tool("nx", "nx"), "run-many", "-t", ",".join(tasks), "--parallel=2", "--outputStyle=static"]


def mono_state(p):
    """For each package: how many of its 300 output files are there and whole."""
    good = {}
    for d in sorted((p / "packages").iterdir()):
        want = (d / "src/index.js").read_text()
        good[d.name] = sum(1 for i in range(300) if (f := d / f"dist/f{i}.js").exists() and f.read_text() == f"// {d.name} {i}\n{want}")
    return good


def no_dist(p):
    for d in (p / "packages").iterdir():
        wipe(d / "dist")


def bump(p, r):
    """New source, so that no older cache entry fits."""
    for d in (p / "packages").iterdir():
        (d / "src/index.js").write_text(f"export const n = '{r}';\n" + "// filler\n" * 400)


def hits(kind, out):
    m = re.search(r"Cached:\s+(\d+) cached" if kind == "turbo" else r"local cache.*?(\d+) out of|existing outputs.*?(\d+) out of", out, re.S)
    return next((int(x) for x in m.groups() if x), 0) if m else 0


def mono_two(name, kind, rounds, folders, clean=True, env=None, second=("build",)):
    a = monorepo(name, kind, clean)
    b = worktree(a, kind) if folders == 2 else a
    cmd, cmd2 = mono_cmd(kind, "build"), mono_cmd(kind, *second)
    log = W / "runs.log"
    ENV["RUNLOG"] = str(log)
    ENV.update(env or {})
    bad, solo, secs, builds, again_hits = [], [], [], [], []
    for r in range(rounds):
        for p in {a, b}:
            bump(p, f"{name}-solo-{r}"), no_dist(p)
        solo.append(alone(cmd, a)["s"])
        for p in {a, b}:
            bump(p, f"{name}-{r}"), no_dist(p)
        log.write_text("")
        t = time.time()
        x, y = together((cmd, a), (cmd2, b, random.choice([0, 0, .3, .6, 1.0])))
        secs.append(time.time() - t)
        builds.append(len(log.read_text().split()))
        after = [mono_state(p) for p in (a, b)]
        for p in {a, b}:
            no_dist(p)
        z = alone(cmd, a)
        w = alone(cmd, b) if b != a else z
        later = [mono_state(p) for p in (a, b)]
        again_hits.append(hits(kind, z["out"]))
        whole = lambda s: all(v == 300 for v in s.values())
        if any(q["rc"] for q in (x, y, z, w)) or not all(map(whole, after + later)):
            short = lambda s: {k: v for k, v in s.items() if v != 300}
            bad.append(dict(rc=[q["rc"] for q in (x, y, z, w)], missing_after_both=[short(s) for s in after], missing_after_restore=[short(s) for s in later],
                            restored_hits=again_hits[-1], out="\n".join(re.findall(r".*(?:Error:|ERR).*", x["out"] + y["out"])[:4])))
        if kind == "turbo" and any(q["missing_after_restore"] for q in bad[-1:]) and not whole(later[0]) and folders == 1 and "healed_by_force" not in bad[-1]:
            wt = worktree(a, kind)
            bump(wt, f"{name}-{r}")
            q = alone(cmd, wt)
            bad[-1]["fresh_worktree_restores"] = dict(rc=q["rc"], hits=hits(kind, q["out"]), whole=whole(mono_state(wt)))
            q = alone(cmd + ["--force"], a)
            no_dist(a)
            alone(cmd, a)
            bad[-1]["healed_by_force"] = whole(mono_state(a))
    daemons = []
    for p in {a, b}:
        f = p / ".nx/workspace-data/d/server-process.json"
        if kind == "nx" and f.exists():
            pid = str(json.loads(f.read_text()).get("processId", 0))
            try:
                rss = subprocess.run(["ps", "-o", "rss=", "-p", pid], capture_output=True, text=True).stdout.strip()
                daemons.append(round(int(rss) / 1024) if rss else "not running")
            except OSError:
                daemons.append("ps not allowed")
    for k in env or {}:
        ENV.pop(k)
    if kind == "nx":
        for p in {a, b}:
            subprocess.run([tool("nx", "nx"), "daemon", "--stop"], cwd=p, env=ENV, capture_output=True)
    report(name, rounds, bad, "8 packages; build_scripts_run: 8 means each was built once, 16 twice; next_run_hits: of 8",
           both_ok_but_wrong=sum(1 for q in bad if not any(q["rc"])),
           cache_poisoned=sum(1 for q in bad if any(q["missing_after_restore"])),
           alone_s=med(solo), together_s=med(secs), build_scripts_run=builds, next_run_hits=again_hits, daemons_mb=daemons)


for kind in ("turbo", "nx"):
    def make(kind):
        def add(suffix, **k):
            name = f"{kind}_{suffix}"
            CASES[name] = lambda n: mono_two(name, kind, n, **k)
        add("two_worktrees", folders=2)
        add("same_folder", folders=1)
        add("same_folder_no_clean", folders=1, clean=False)
        add("build_beside_test", folders=1, second=("test",))
        if kind == "nx":
            add("same_folder_no_daemon", folders=1, env={"NX_DAEMON": "false"})
            add("two_worktrees_no_daemon", folders=2, env={"NX_DAEMON": "false"})
    make(kind)

if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("workdir")
    ap.add_argument("cases", nargs="*", help=", ".join(CASES))
    ap.add_argument("--rounds", type=int, default=10)
    o = ap.parse_args()
    unknown = [c for c in o.cases if c not in CASES]
    if unknown:
        sys.exit(f"unknown: {unknown}; known: {', '.join(CASES)}")
    setup(o.workdir)
    for c in o.cases or CASES:
        print("==", c, flush=True)
        CASES[c](o.rounds)
