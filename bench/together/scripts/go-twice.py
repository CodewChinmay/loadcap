#!/usr/bin/env python3
"""What happens when Go tools run twice at the same time?

    python3 go-twice.py                      all experiments, 10 rounds each
    python3 go-twice.py build cover -n 20    only these, 20 rounds
    python3 go-twice.py --list

Needs go and git on the PATH; golangci-lint, gopls and stringer for their own experiments.
Everything (HOME, module cache, build cache, projects) lies in a new temporary folder that is
removed at the end (--keep keeps it). Your own caches are neither read nor written; the first run
downloads three small modules from the module proxy, everything after that is offline.
Each go command gets one core (GOMAXPROCS=1, -p=1) unless an experiment says otherwise, so that two
at once measure what they share and not only that the processor is full. CORES=4 changes that.
"""
import argparse, collections, hashlib, json, os, re, shutil, signal, subprocess, sys, tempfile, threading, time

CORES = os.environ.get("CORES", "1")
MARK = ".made-by-go-twice"
top = None
base = {}


# ---------------------------------------------------------------- running things
class Run:
    """One command: started now, finish() gives code, output, seconds, processor seconds."""

    def __init__(self, cmd, cwd, **env):
        self.out = tempfile.TemporaryFile(dir=top)
        self.t0 = time.time()
        self.p = subprocess.Popen(cmd, cwd=cwd, env={**base, **env}, stdin=subprocess.DEVNULL,
                                  stdout=self.out, stderr=subprocess.STDOUT)
        self.th = threading.Thread(target=self._wait)
        self.th.start()

    def _wait(self):
        _, st, ru = os.wait4(self.p.pid, 0)
        self.end = time.time()
        self.code = self.p.returncode = os.waitstatus_to_exitcode(st)
        self.secs, self.cpu = self.end - self.t0, ru.ru_utime + ru.ru_stime
        self.rss = ru.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)

    def finish(self):
        self.th.join()
        self.out.seek(0)
        self.text = self.out.read().decode(errors="replace").replace(top, "$TOP")
        self.out.close()
        return self


def one(cmd, cwd, **env):
    return Run(cmd, cwd, **env).finish()


def ok(cmd, cwd, **env):
    r = one(cmd, cwd, **env)
    if r.code:
        sys.exit("setup failed: %s\n%s" % (cmd, r.text))
    return r


def both(*jobs):
    t = time.time()
    rs = [Run(*j[:2], **(j[2] if len(j) > 2 else {})) for j in jobs]
    rs = [r.finish() for r in rs]
    return rs, time.time() - t


def drop(path):
    """Delete only below our own marked folder."""
    path = os.path.realpath(path)
    assert os.path.isfile(os.path.join(top, MARK)) and path.startswith(top + os.sep), path
    if os.path.isdir(path):
        def again(f, p, _):
            os.chmod(os.path.dirname(p), 0o755); os.chmod(p, 0o755); f(p)
        shutil.rmtree(path, onerror=again)
    elif os.path.exists(path):
        os.remove(path)


def copy(src, dst):
    drop(dst)
    if subprocess.call(["cp", "-Rc" if sys.platform == "darwin" else "-R", src, dst], stderr=subprocess.DEVNULL):
        drop(dst)
        subprocess.check_call(["cp", "-R", src, dst])


def sha(p):
    try:
        with open(p, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:12]
    except FileNotFoundError:
        return "missing"


def write(p, s):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(s)


def med(xs):
    xs = sorted(xs)
    return round(xs[len(xs) // 2], 2) if xs else None


def last(text, pat=None):
    ls = [l for l in text.splitlines() if l.strip()]
    if pat:
        ls = [l for l in ls if re.search(pat, l)] or ls
    return ls[-1][:300] if ls else ""


# ---------------------------------------------------------------- the project
PK = 40


def project(d):
    write(d + "/go.mod", "module example.com/shop\n\ngo 1.26\n")
    for i in range(PK):
        n = "p%02d" % i
        imp = '\t"example.com/shop/p%02d"\n' % (i - 1) if i % 4 else ""
        use = "p%02d.Sum(xs)" % (i - 1) if i % 4 else "0"
        funcs = "".join("""
type Item%(k)d struct {
	Name  string `json:"name"`
	Price int    `json:"price"`
	Tags  map[string][]int
}

func (it Item%(k)d) Total(q int) (int, error) {
	if q < 0 {
		return 0, fmt.Errorf("item%(k)d %%s: bad quantity %%d", it.Name, q)
	}
	switch {
	case q > 100:
		return it.Price * q * 9 / 10, nil
	case q > 10:
		return it.Price*q - %(k)d, nil
	}
	return it.Price * q, nil
}

func Load%(k)d(r io.Reader) ([]Item%(k)d, error) {
	var out []Item%(k)d
	if err := json.NewDecoder(r).Decode(&out); err != nil {
		return nil, fmt.Errorf("load%(k)d: %%w", err)
	}
	sort.Slice(out, func(a, b int) bool { return out[a].Price < out[b].Price })
	return out, nil
}
""" % {"k": k} for k in range(12))
        write("%s/%s/%s.go" % (d, n, n), 'package %s\n\nimport (\n\t"encoding/json"\n\t"fmt"\n\t"io"\n\t"sort"\n%s)\n\n'
              '// Sum adds.\nfunc Sum(xs []int) int {\n\tt := %s\n\tfor _, x := range xs {\n\t\tt += x\n\t}\n\treturn t\n}\n%s' % (n, imp, use, funcs))
        write("%s/%s/%s_test.go" % (d, n, n), """package %s

import (
	"strings"
	"testing"
)

func TestLoad(t *testing.T) {
	xs, err := Load0(strings.NewReader(`[{"name":"b","price":2},{"name":"a","price":1}]`))
	if err != nil || len(xs) != 2 || xs[0].Price != 1 {
		t.Fatal(xs, err)
	}
	if n, _ := xs[1].Total(20); n != 40 {
		t.Fatal(n)
	}
}
""" % n)
    write(d + "/cmd/shop/main.go", 'package main\n\nimport (\n\t"fmt"\n\t"net/http"\n\t"os"\n\n%s)\n\nvar version = "none"\n\n'
          'func main() {\n\tif len(os.Args) > 1 {\n\t\t_ = http.ListenAndServe(os.Args[1], nil)\n\t}\n\tt := 0\n%s\tfmt.Println("shop", version, t)\n}\n' % (
              "".join('\t"example.com/shop/p%02d"\n' % i for i in range(PK)),
              "".join("\tt += p%02d.Sum([]int{1})\n" % i for i in range(PK))))


GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main"]


def setup():
    """top/seed/{mod,cache}: module cache and a build cache with only the standard library in it."""
    seed = top + "/seed"
    project(top + "/a")
    ok(GIT + ["init", "-q"], top + "/a")
    ok(GIT + ["add", "."], top + "/a")
    ok(GIT + ["commit", "-qm", "one"], top + "/a")
    ok(GIT + ["worktree", "add", "-q", "--detach", top + "/b"], top + "/a")
    dl = top + "/dl"
    write(dl + "/go.mod", "module example.com/dl\n\ngo 1.26\n")
    env = {"GOPROXY": "https://proxy.golang.org", "GOCACHE": seed + "/cache", "GOMODCACHE": seed + "/mod"}
    ok(["go", "mod", "download"] + MODS, dl, **env)
    ok(["go", "build", "-p=2", "encoding/json", "net/http", "sort", "testing", "embed"], top + "/a", **env)
    ok(["go", "build", "-p=2", "-trimpath", "encoding/json", "net/http", "sort"], top + "/a", **env)
    ok(["go", "vet", "-p=2", "encoding/json", "net/http"], top + "/a", **env)
    ok(["go", "test", "-p=2", "-run=NONE", "sort"], top + "/a", **env)
    base["GOPROXY"] = "file://" + seed + "/mod/cache/download"
    fresh()


MODS = ["golang.org/x/text@v0.30.0", "github.com/google/uuid@v1.6.0", "github.com/pkg/errors@v0.9.1",
        "golang.org/x/tools@v0.38.0", "golang.org/x/mod@v0.29.0", "golang.org/x/sync@v0.17.0"]


def fresh(mod=False):
    copy(top + "/seed/cache", top + "/cache")
    if mod or not os.path.isdir(top + "/mod"):
        if mod == "empty":
            drop(top + "/mod"); os.makedirs(top + "/mod")
        else:
            copy(top + "/seed/mod", top + "/mod")


def reset(*ds):
    for d in ds or (top + "/a", top + "/b"):
        ok(["git", "checkout", "-qf", "."], d)
        ok(["git", "clean", "-fdqx"], d)


# ---------------------------------------------------------------- experiments
EXP = collections.OrderedDict()


def exp(f):
    EXP[f.__name__.replace("_", "-")] = f
    return f


def verify_cache(d):
    """Does the cache left behind still give right results? (go compares every entry with a new build)"""
    r = one(["go", "build", "-o", os.devnull, "./cmd/shop"], d, GODEBUG="gocacheverify=1")
    return r.code == 0


def twice(n, cmd, da, db, check=None, env_a={}, env_b={}, prep=None, **more):
    """Alone, one after the other, both at once; the same start (standard library cached) each time."""
    alone, seq, wall, cpu1, cpu2, codes, bad, texts = [], [], [], [], [], collections.Counter(), 0, collections.Counter()
    for i in range(n):
        if i < 3:
            fresh(); reset(); prep and prep()
            r = one(cmd, da, **env_a); alone.append(r.secs); cpu1.append(r.cpu); assert r.code == 0, r.text
            r2 = one(cmd, db, **env_b); seq.append(r.secs + r2.secs); cpu1[-1] = (r.cpu, r2.cpu)
        fresh(); reset(); prep and prep()
        rs, w = both((cmd, da, env_a), (cmd, db, env_b))
        wall.append(w); cpu2.append(sum(r.cpu for r in rs))
        wrong = check(rs) if check else None
        for r in rs:
            codes[r.code] += 1
            if r.code: texts[last(r.text)] += 1
        if wrong: texts[wrong] += 1
        if wrong or any(r.code for r in rs) or one(cmd, da, **env_a).code: bad += 1
    return dict(rounds=n, bad=bad, cache_right_after_last_round=verify_cache(da), codes=dict(codes), alone_s=med(alone), one_after_other_s=med(seq), at_once_s=med(wall),
                cpu_one_after_other=med([a + b for a, b in cpu1]), cpu_second_run=med([b for a, b in cpu1]),
                cpu_at_once=med(cpu2), messages=dict(texts.most_common(4)), **more)


@exp
def build_folders(n):
    """go build in two worktrees, shared build cache"""
    a, b = top + "/a", top + "/b"
    res = {}
    for name, cmd in (("plain", ["go", "build", "-o", "shop", "./cmd/shop"]),
                      ("trimpath", ["go", "build", "-trimpath", "-buildvcs=false", "-o", "shop", "./cmd/shop"])):
        fresh(); reset()
        ok(cmd, a); ok(cmd, b)
        want = [sha(a + "/shop"), sha(b + "/shop")]
        res[name] = twice(n, cmd, a, b, lambda rs: None if [sha(a + "/shop"), sha(b + "/shop")] == want else "WRONG BINARY",
                          same_binary_in_both=want[0] == want[1])
    return res


@exp
def build_same(n):
    """go build twice in one folder: the same output file, and two versions into the same output file"""
    a = top + "/a"
    cmd = ["go", "build", "-o", "shop", "./cmd/shop"]
    fresh(); reset(); ok(cmd, a); want = sha(a + "/shop")
    res = {"same": twice(n, cmd, a, a, lambda rs: None if sha(a + "/shop") == want else "WRONG BINARY")}
    got, bad = collections.Counter(), 0
    for i in range(n):
        c = [["go", "build", "-ldflags=-X main.version=" + v, "-o", "shop", "./cmd/shop"] for v in ("one", "two")]
        rs, _ = both((c[0], a), (c[1], a))
        r = one([a + "/shop"], a)
        got[r.text.strip() if r.code == 0 else "BROKEN %s" % r.code] += 1
        bad += any(x.code for x in rs) or r.code != 0
    res["two versions, one output"] = dict(rounds=n, bad=bad, program_says=dict(got))
    return res


@exp
def build_beside_test(n):
    """go build beside go test and go vet in one folder"""
    a, codes, texts, wall, seq, bad = top + "/a", collections.Counter(), collections.Counter(), [], [], 0
    cs = [["go", "build", "-o", "shop", "./cmd/shop"], ["go", "test", "./p0..."], ["go", "vet", "./p0..."]]
    for i in range(n):
        fresh(); reset()
        if i < 3:
            seq.append(sum(ok(c, a).secs for c in cs)); fresh(); reset()
        rs, w = both(*[(c, a) for c in cs]); wall.append(w)
        for r in rs:
            codes[r.code] += 1
            if r.code: texts[last(r.text)] += 1
        bad += any(r.code for r in rs)
    return dict(rounds=n, bad=bad, cache_right_after_last_round=verify_cache(a), codes=dict(codes), one_after_other_s=med(seq), three_at_once_s=med(wall), messages=dict(texts))


@exp
def test_folders(n):
    """go test ./... in two worktrees"""
    return twice(n, ["go", "test", "./..."], top + "/a", top + "/b")


@exp
def test_same(n):
    """go test ./... twice in one folder"""
    return twice(n, ["go", "test", "./..."], top + "/a", top + "/a")


@exp
def test_port(n):
    """a test that listens on a fixed port, and the same test on port 0, in two worktrees"""
    t = '''package port
import ("net"; "testing"; "time")
func TestServer(t *testing.T) {
	l, err := net.Listen("tcp", "127.0.0.1:%s")
	if err != nil { t.Fatal(err) }
	time.Sleep(500 * time.Millisecond)
	l.Close()
}
'''
    res = {}
    for port in (os.environ.get("TRIAL_PORT", "8760"), "0"):
        for d in "ab":
            write("%s/%s/port/port_test.go" % (top, d), t % port)
        codes, texts, bad = collections.Counter(), collections.Counter(), 0
        for i in range(n):
            rs, _ = both(*[(["go", "test", "-count=1", "./port"], top + "/" + d) for d in "ab"])
            bad += any(r.code for r in rs)
            for r in rs:
                codes[r.code] += 1
                if r.code: texts[last(r.text, "listen").strip()] += 1
        res["port " + port] = dict(rounds=n, bad=bad, codes=dict(codes), messages=dict(texts))
    reset()
    return res


def profile(path):
    """(is it well formed, set of blocks, coverage by go tool cover)"""
    r = one(["go", "tool", "cover", "-func", path], top + "/a")
    try:
        ls = open(path).read().split("\n")
    except FileNotFoundError:
        return "missing", 0, ""
    broken = [l for l in ls[1:] if l and not re.fullmatch(r"\S+\.go:\d+\.\d+,\d+\.\d+ \d+ \d+", l)]
    good = set(l for l in ls[1:] if l) - set(broken)
    return ("error: " + last(r.text) if r.code else ""), len(good), last(r.text)


@exp
def cover(n):
    """go test -coverprofile=cover.out twice in one folder: the same file"""
    a, res = top + "/a", {}
    f = a + "/cover.out"
    cases = {
        "same packages": (["./..."], ["./..."], "cover.out", "cover.out"),
        "different packages": (["./p0..."], ["./p1..."], "cover.out", "cover.out"),
        "different packages, two files": (["./p0..."], ["./p1..."], "cover.out", "cover2.out"),
    }
    for name, (x, y, fx, fy) in cases.items():
        cmd = lambda pk, out: ["go", "test", "-p=2", "-count=1", "-coverprofile=" + out] + pk
        fresh(); reset()
        ok(cmd(x, "x.out"), a); ok(cmd(y, "y.out"), a)
        want = (profile(a + "/x.out"), profile(a + "/y.out"))
        out, codes, bad, silent = collections.Counter(), collections.Counter(), 0, 0
        for i in range(n):
            drop(f); drop(a + "/cover2.out")
            rs, _ = both((cmd(x, fx), a), (cmd(y, fy), a))
            codes.update(r.code for r in rs)
            p = profile(f)
            fine = p in want if fx == fy else (p == want[0] and profile(a + "/" + fy) == want[1])
            quiet = not fine and not any(r.code for r in rs)
            bad += not fine; silent += quiet
            out["%s | %d blocks | %s" % ("fine" if fine else "WRONG", p[1], re.sub(r"\s+", " ", p[0] or p[2]))] += 1
        res[name] = dict(rounds=n, bad=bad, both_said_ok_but_profile_wrong=silent, codes=dict(codes), expected=want, seen=dict(out.most_common(8)))
    reset()
    return res


@exp
def get_same(n):
    """two go get in one folder; go get beside go mod tidy"""
    a, res = top + "/a", {}
    cases = {"two go get": (["go", "get", "github.com/google/uuid@v1.6.0"], ["go", "get", "github.com/pkg/errors@v0.9.1"]),
             "go get beside go mod tidy": (["go", "get", "github.com/google/uuid@v1.6.0"], ["go", "mod", "tidy"])}
    fresh(True)
    for name, cs in cases.items():
        codes, texts, mods, lost, silent = collections.Counter(), collections.Counter(), collections.Counter(), 0, 0
        for i in range(n):
            reset(a)
            rs, _ = both(*[(c, a) for c in cs])
            m = open(a + "/go.mod").read()
            got = [w for w in ("uuid", "errors") if w in m]
            mods[" + ".join(got) or "neither"] += 1
            for r in rs:
                codes[r.code] += 1
                if r.code: texts[last(r.text)] += 1
            miss = name == "two go get" and len(got) < 2
            lost += miss or any(r.code for r in rs); silent += miss and not any(r.code for r in rs)
        res[name] = dict(rounds=n, bad=lost, change_lost_without_error=silent, codes=dict(codes), go_mod_has=dict(mods), messages=dict(texts))
    reset()
    return res


@exp
def download(n):
    """empty module cache: go mod download in two folders at once (from a local proxy)"""
    alone, wall, bad, codes = [], [], 0, collections.Counter()
    ds = []
    for d in "xy":
        write(top + "/" + d + "/go.mod", "module example.com/" + d + "\n\ngo 1.26\n")
        ds.append(top + "/" + d)
    for i in range(n):
        if i < 3:
            fresh("empty"); alone.append(ok(["go", "mod", "download"] + MODS, ds[0]).secs)
        fresh("empty")
        rs, w = both(*[(["go", "mod", "download"] + MODS, d) for d in ds]); wall.append(w)
        codes.update(r.code for r in rs)
        copy(ds[0], top + "/z")
        v = one(["diff", "-rq", top + "/seed/mod", top + "/mod"], top)
        diff = [l for l in v.text.splitlines() if "cache" not in l]
        bad += any(r.code for r in rs) or bool(diff)
    fresh(True)
    return dict(rounds=n, bad=bad, codes=dict(codes), alone_s=med(alone), at_once_s=med(wall))


@exp
def clean_beside(n):
    """go clean -cache and go clean -modcache in one terminal while the other builds"""
    a, res = top + "/a", {}
    write(a + "/usesmod/main.go", 'package main\nimport ("golang.org/x/text/language"; "golang.org/x/text/message")\nfunc main() { message.NewPrinter(language.English).Println(1) }\n')
    fresh(True)
    ok(["go", "get", "golang.org/x/text@v0.30.0"], a)
    cmd = ["go", "build", "./..."]
    for what in ("-cache", "-modcache"):
        codes, texts, bad, after = collections.Counter(), collections.Counter(), 0, 0
        for i in range(n):
            fresh(True)
            r = Run(cmd, a)
            time.sleep(0.15 + 0.25 * i)
            c = one(["go", "clean", what], a)
            r.finish(); codes[r.code] += 1
            if r.code: texts[last(re.sub(r"p\d\d", "pNN", r.text), "no such|could not|cannot|not in std")] += 1
            if c.code: texts["go clean: " + last(c.text)] += 1
            bad += bool(r.code); after += one(cmd, a).code != 0
        res["go clean " + what] = dict(rounds=n, bad=bad, codes=dict(codes), next_build_alone_failed=after, messages=dict(texts.most_common(6)))
    fresh(True); reset()
    return res


@exp
def generate_beside_build(n):
    """go generate (stringer) in a loop while go build runs in the same folder; and two go generate at once"""
    a = top + "/a"
    names = ["Kind%04d" % i for i in range(3000)]
    write(a + "/kind/kind.go", "package kind\n\n//go:generate stringer -type=Kind\n\ntype Kind int\n\nconst (\n\t%s Kind = iota\n\t%s\n)\n\nfunc Name(k Kind) string { return k.String() }\n" % (names[0], "\n\t".join(names[1:])))
    ok(["go", "generate", "./kind"], a)
    f = a + "/kind/kind_string.go"; want = sha(f)
    codes, texts, bad, builds, gens, wrong = collections.Counter(), collections.Counter(), 0, 0, 0, 0
    for i in range(n):
        g = Run(["go", "generate", "./kind"], a); gens += 1
        while g.th.is_alive():
            r = one(["go", "build", "./kind"], a); builds += 1; codes[r.code] += 1
            if r.code: bad += 1; texts[last(r.text)] += 1
        g.finish()
        rs, _ = both(*[(["go", "generate", "./kind"], a)] * 2)
        wrong += sha(f) != want or any(r.code for r in rs)
    reset()
    return dict(generates=gens, builds_beside=builds, bad=bad, codes=dict(codes), messages=dict(texts.most_common(4)),
                two_generates=dict(rounds=n, bad=wrong))


def lint_env():
    return {"GOLANGCI_LINT_CACHE": top + "/lintcache"}


@exp
def lint(n):
    """golangci-lint run: two worktrees, one folder, with both settings"""
    a, b, res = top + "/a", top + "/b", {}
    cmd = ["golangci-lint", "run", "--concurrency=" + CORES, "--max-same-issues=0", "--max-issues-per-linter=0", "./..."]
    env = lint_env()

    def clear():
        drop(top + "/lintcache"); fresh()
    clear(); reset()
    for d in (a, b):  # something to find in every package
        for i in range(PK):
            write("%s/p%02d/bad.go" % (d, i), 'package p%02d\n\nimport "os"\n\nfunc unused(p string) {\n\tos.Remove(p)\n}\n' % i)
    alone = [one(cmd, a, **env)]
    want = alone[0].text
    for i in range(2):
        clear(); alone.append(one(cmd, a, **env))
    res["alone"] = dict(s=med([r.secs for r in alone]), cpu=med([r.cpu for r in alone]), rss_mb=med([r.rss for r in alone]), code=alone[0].code, says=last(want))
    for name, flag, db in (("two folders", [], b), ("one folder", [], a), ("two folders, --allow-serial-runners", ["--allow-serial-runners"], b),
                           ("two folders, --allow-parallel-runners", ["--allow-parallel-runners"], b),
                           ("one folder, --allow-parallel-runners", ["--allow-parallel-runners"], a)):
        codes, texts, wall, gave, bad, after = collections.Counter(), collections.Counter(), [], [], 0, 0
        for i in range(n):
            clear()
            rs, w = both((cmd + flag, a, env), (cmd + flag, db, env)); wall.append(w)
            for r in rs:
                codes[r.code] += 1
                if r.code != alone[0].code: gave.append(r.secs); texts[r.text.strip()[-300:]] += 1
                elif r.text != want: texts["OTHER RESULT: " + last(r.text)] += 1
            bad += any(r.code != alone[0].code or r.text != want for r in rs)
            after += one(cmd, a, **env).text != want
        res[name] = dict(rounds=n, bad=bad, codes=dict(codes), at_once_s=med(wall), gave_up_after_s=med(gave), next_run_alone_wrong=after, messages=dict(texts.most_common(4)))
    return res


@exp
def lint_three(n):
    """three golangci-lint --allow-serial-runners, each with an empty cache of its own: do they really take turns?"""
    a, res = top + "/a", []
    cmd = ["golangci-lint", "run", "--concurrency=1", "--allow-serial-runners", "./..."]

    def go(k):
        drop(top + "/lint%d" % k)
        return Run(cmd, a, GOLANGCI_LINT_CACHE=top + "/lint%d" % k)
    fresh(); reset(); go(0).finish(); alone = go(0).finish().secs
    for i in range(n):
        rs = [go(k) for k in range(3)]
        res.append([round(x, 1) for x in sorted(r.finish().secs for r in rs)])
    return dict(rounds=n, alone_s=round(alone, 1), ends_after_s=res)


# ---------------------------------------------------------------- gopls
class Lsp:
    def __init__(self, root, args=()):
        self.root, self.n = root, 0
        self.err = tempfile.TemporaryFile(dir=top)
        self.p = subprocess.Popen(["gopls", *args], cwd=root, env=base, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err)
        self.diag, self.answers = {}, {}
        threading.Thread(target=self._read, daemon=True).start()
        uri = "file://" + root
        self.ask("initialize", {"processId": None, "rootUri": uri, "workspaceFolders": [{"uri": uri, "name": "w"}],
                                "capabilities": {"workspace": {"configuration": False}}})
        self.send("initialized", {})

    def _read(self):
        f = self.p.stdout
        while True:
            size = 0
            while True:
                l = f.readline()
                if not l: return
                if l == b"\r\n": break
                if l.lower().startswith(b"content-length"): size = int(l.split(b":")[1])
            m = json.loads(f.read(size))
            if "method" in m and "id" in m:
                self._w({"jsonrpc": "2.0", "id": m["id"], "result": None})
            elif "id" in m: self.answers[m["id"]] = m
            elif m["method"] == "textDocument/publishDiagnostics": self.diag[m["params"]["uri"]] = m["params"]["diagnostics"]

    def _w(self, m):
        b = json.dumps(m).encode()
        self.p.stdin.write(b"Content-Length: %d\r\n\r\n" % len(b) + b); self.p.stdin.flush()

    def send(self, method, params): self._w({"jsonrpc": "2.0", "method": method, "params": params})

    def ask(self, method, params, limit=120):
        self.n += 1; i = self.n
        self._w({"jsonrpc": "2.0", "id": i, "method": method, "params": params})
        t = time.time()
        while i not in self.answers:
            if time.time() - t > limit: raise TimeoutError(method)
            time.sleep(0.01)
        return self.answers.pop(i)

    def work(self):
        p = self.root + "/p07/p07.go"; uri = "file://" + p
        self.send("textDocument/didOpen", {"textDocument": {"uri": uri, "languageId": "go", "version": 1, "text": open(p).read()}})
        r = self.ask("textDocument/references", {"textDocument": {"uri": uri}, "position": {"line": 11, "character": 6}, "context": {"includeDeclaration": True}})
        return len(r.get("result") or [])

    def close(self):
        try:
            self.ask("shutdown", None, 20); self.send("exit", None)
        except Exception: pass
        return peak(self.p)


def peak(p, limit=10):
    """wait for the end of a process and say how much memory it had at most, in MB"""
    t = time.time()
    while True:
        pid, st, ru = os.wait4(p.pid, os.WNOHANG)
        if pid: break
        if time.time() - t > limit: p.send_signal(signal.SIGKILL)
        time.sleep(0.05)
    p.returncode = os.waitstatus_to_exitcode(st)
    return ru.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)


@exp
def gopls(n):
    """two gopls (one per worktree) against one shared daemon (gopls -remote=...)"""
    a, b, res = top + "/a", top + "/b", {}
    sock = tempfile.mktemp(prefix="gp", dir="/tmp")
    for name in ("one", "two servers", "two servers, one folder", "one daemon, two editors"):
        t_, mem, bad, found = [], [], 0, collections.Counter()
        for i in range(n):
            fresh(); drop(top + "/home"); os.makedirs(top + "/home")
            d, args = None, ()
            if "daemon" in name:
                d = subprocess.Popen(["gopls", "-listen=unix;" + sock], env=base, stderr=subprocess.DEVNULL)
                while not os.path.exists(sock): time.sleep(0.02)
                args = ("-remote=unix;" + sock,)
            t0, out, ls = time.time(), [], []

            def go(root):
                l = Lsp(root, args); ls.append(l); out.append(l.work())
            ts = [threading.Thread(target=go, args=(r,)) for r in {"one": [a], "two servers, one folder": [a, a]}.get(name, [a, b])]
            [t.start() for t in ts]; [t.join() for t in ts]
            t_.append(time.time() - t0)
            found.update(out); bad += len(set(out)) != 1 or not out[0] or len(out) != len(ts)
            mem.append(sum(l.close() for l in ls))
            if d:
                d.terminate(); mem[-1] += peak(d)
                if os.path.exists(sock): os.remove(sock)
        res[name] = dict(rounds=n, bad=bad, s=med(t_), peak_memory_mb_all_together=med(mem), references_found=dict(found))
    return res


@exp
def gopls_beside_build(n):
    """gopls starts on a worktree while go build and go test run there"""
    a, bad, found = top + "/a", 0, collections.Counter()
    for i in range(n):
        fresh(); reset()
        rs = [Run(["go", "build", "-o", "shop", "./cmd/shop"], a), Run(["go", "test", "./p0..."], a)]
        l = Lsp(a); k = l.work(); found[k] += 1; l.close()
        rs = [r.finish() for r in rs]
        bad += any(r.code for r in rs) or not k
    return dict(rounds=n, bad=bad, cache_right_after_last_round=verify_cache(a), references_found=dict(found))


def main():
    global top
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("what", nargs="*"); ap.add_argument("-n", type=int, default=10)
    ap.add_argument("--keep", action="store_true"); ap.add_argument("--list", action="store_true")
    o = ap.parse_args()
    if o.list:
        for k, f in EXP.items(): print("%-24s %s" % (k, f.__doc__.split("\n")[0]))
        return
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    top = os.path.realpath(tempfile.mkdtemp(prefix="go-twice-"))
    write(top + "/" + MARK, "")
    for d in ("home", "tmp", "gopath"): os.makedirs(top + "/" + d)
    base.update({k: v for k, v in os.environ.items() if not k.startswith(("GO", "GIT_", "XDG_", "GOLANGCI"))})
    base.update(HOME=top + "/home", TMPDIR=top + "/tmp/", GOPATH=top + "/gopath", GOCACHE=top + "/cache", GOMODCACHE=top + "/mod",
                GOENV="off", GOTOOLCHAIN="local", GOSUMDB="off", GOFLAGS="-p=" + CORES, GOMAXPROCS=CORES, GOTELEMETRY="off", CGO_ENABLED="0")
    try:
        setup()
        for k in o.what or EXP:
            t = time.time()
            print(json.dumps({k: EXP[k](o.n), "took_s": round(time.time() - t)}, indent=1), flush=True)
    finally:
        if o.keep: print("kept", top, file=sys.stderr)
        else:
            t, m = top, os.path.isfile(top + "/" + MARK)
            if m and os.path.basename(t).startswith("go-twice-"):
                for e in os.listdir(t):
                    if e != MARK: drop(t + "/" + e)
                os.remove(t + "/" + MARK); os.rmdir(t)


if __name__ == "__main__":
    main()
