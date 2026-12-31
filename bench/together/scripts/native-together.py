#!/usr/bin/env python3
"""What happens when C and C++ build tools run twice at the same time?

    python3 native-together.py [--rounds 10] [--jobs 1] [--skip 0] [--keep] [CASE or TOOL ...]
    python3 native-together.py --list

Makes a new temporary folder with a small C++ project of its own (copies a and b,
whose programs print "a 42" and "b 42"), a home folder and caches, runs each case
there and prints one JSON line per case. Deletes only that temporary folder.
Needs a C++ compiler, and of make, ninja, cmake, ccache, meson, bazel those whose
cases you ask for (on PATH). The bazel cases download rules_cc once; nothing else
needs a network. macOS and Linux.
"""
import argparse, collections, glob, json, os, random, re, shutil, signal, statistics, subprocess, sys, tempfile, time

BASE = os.path.realpath(tempfile.mkdtemp(prefix="native-together-"))
MARK = os.path.join(BASE, ".made-by-native-together")
open(MARK, "w").close()
A, B = BASE + "/a", BASE + "/b"
N = 6                      # C++ files; each doubles its number, so the right sum is 42
MAC = sys.platform == "darwin"
ROUNDS, JOBS, SKIP = 10, 1, 0
CASES = collections.OrderedDict()
ENV = {k: v for k, v in os.environ.items()
       if not re.match(r"(MAKE|MFLAGS|GNUMAKE|NINJA|CMAKE|CTEST|CCACHE|MESON|BAZEL|CXX|CC|AR|CFLAGS|CXXFLAGS)", k)}


def wipe(path):
    """Delete a file or folder, but only below the temporary folder this script made."""
    path = os.path.realpath(path)
    if not (os.path.exists(MARK) and path.startswith(BASE + os.sep)):
        raise SystemExit("refusing to delete " + path)
    if os.path.isdir(path):
        subprocess.run(["chmod", "-R", "u+w", path], stderr=subprocess.DEVNULL)
        shutil.rmtree(path, ignore_errors=True)
        if os.path.exists(path):
            time.sleep(0.5)
            shutil.rmtree(path)
    elif os.path.exists(path):
        os.remove(path)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def read(path):
    try:
        with open(path, errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def tool(name):
    """The real compiler: on a Mac not the stand-in in /usr/bin."""
    if MAC:
        return subprocess.check_output(["xcrun", "--find", name], text=True).strip()
    return shutil.which(name) or name


def setup_env():
    home = BASE + "/home"
    os.makedirs(home)
    ENV.update(HOME=home, XDG_CACHE_HOME=home + "/.cache", XDG_CONFIG_HOME=home + "/.config",
               TMPDIR=BASE + "/t", CCACHE_DIR=BASE + "/ccache", PYTHONDONTWRITEBYTECODE="1")
    os.makedirs(BASE + "/t")
    ENV["CXX"], ENV["AR"] = tool("clang++" if MAC else "c++"), tool("ar")
    if MAC:
        ENV["CC"] = tool("clang")
        ENV["SDKROOT"] = subprocess.check_output(["xcrun", "--show-sdk-path"], text=True).strip()


def sources(d, who):
    wipe(d)
    write(d + "/who.txt", who + "\n")
    # a generated header of about 300 KB; the generator needs about 0.4 seconds, as a code generator easily does
    write(d + "/gen.py", """import sys, time
who = open(sys.argv[1]).read().strip()
for i in range(9000):
    print("#define TABLE_%05d %d" % (i, i))
    if i % 900 == 0:
        time.sleep(0.04)
print('#define WHO "%s"' % who)
print("#define HAVE_DOUBLE 1")
""")
    write(d + "/common.h", "#pragma once\n#define FACTOR 2\n")
    for i in range(1, N + 1):
        write(f"{d}/f{i}.cc", f"""#include <regex>
#include <map>
#include <string>
{'#include "common.h"' if i == 1 else "#define FACTOR 2"}
#include "config.h"
int f{i}() {{
    std::regex r("([a-z]+)([0-9]+)"); std::smatch m; std::string s = "n{i}";
    std::map<std::string, int> t; if (std::regex_match(s, m, r)) t[m[1]] = std::stoi(m[2]);
#ifdef HAVE_DOUBLE
    return t["n"] * FACTOR;
#else
    return t["n"];
#endif
}}
""")
    decl = "".join(f"int f{i}();" for i in range(1, N + 1))
    total = "+".join(f"f{i}()" for i in range(1, N + 1))
    write(d + "/main.cc", f'#include <cstdio>\n#include "config.h"\n{decl}\n'
                          f'int main() {{ std::printf("%s %d\\n", WHO, {total}); }}\n')


class Run:
    def __init__(self, cmd, cwd, env=None):
        self.cmd, self.cwd = cmd, cwd
        self.log = tempfile.TemporaryFile(mode="w+", errors="replace")
        self.start = time.time()
        self.p = subprocess.Popen(cmd, cwd=cwd, env=dict(ENV, **(env or {})), stdin=subprocess.DEVNULL,
                                  stdout=self.log, stderr=subprocess.STDOUT, shell=isinstance(cmd, str),
                                  start_new_session=True)

    def wait(self, limit=600):
        try:
            pid, status, ru = None, None, None
            end = time.time() + limit
            while time.time() < end:
                pid, status, ru = os.wait4(self.p.pid, os.WNOHANG)
                if pid:
                    break
                time.sleep(0.01)
            else:
                os.killpg(self.p.pid, signal.SIGKILL)
                pid, status, ru = os.wait4(self.p.pid, 0)
            self.p.returncode = os.waitstatus_to_exitcode(status)
        finally:
            self.sec = time.time() - self.start
        self.rc = self.p.returncode
        self.log.seek(0)
        self.out = self.log.read()
        self.log.close()
        return self


def run(cmd, cwd, env=None):
    return Run(cmd, cwd, env).wait()


def must(cmd, cwd, env=None):
    r = run(cmd, cwd, env)
    if r.rc:
        raise SystemExit(f"{cmd} failed alone:\n{r.out[-3000:]}")
    return r


def two(c1, d1, c2, d2, gap=0.0, e1=None, e2=None):
    r1 = Run(c1, d1, e1)
    time.sleep(gap)
    r2 = Run(c2, d2, e2)
    # reap in either order, so that both times are right
    while True:
        done = [r for r in (r1, r2) if not hasattr(r, "rc") and
                os.waitid(os.P_PID, r.p.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)]
        for r in done:
            r.wait()
        if hasattr(r1, "rc") and hasattr(r2, "rc"):
            return r1, r2
        if time.time() - r1.start > 900:
            for r in (r1, r2):
                if not hasattr(r, "rc"):
                    os.killpg(r.p.pid, signal.SIGKILL)
        time.sleep(0.01)


def says(path, who):
    """'' if the program prints what it should, otherwise what is wrong."""
    if not os.path.exists(path):
        return "no program"
    r = run([path], BASE)
    want = f"{who} 42"
    return "" if r.rc == 0 and r.out.strip() == want else f"exit {r.rc}, prints {r.out.strip()[:60]!r} instead of {want!r}"


BADLINE = re.compile(r"(error|fatal|warning: (bad|premature)|\*\*\*|No such file|Another|Waiting|already using|killed|cannot|can't|unknown|corrupt|failed|FAILED|recover)", re.I)


def lines(r, n=4):
    seen = []
    for x in r.out.splitlines():
        x = x.strip().replace(BASE, "<tmp>")
        if BADLINE.search(x) and x not in seen:
            seen.append(x[:260])
    return seen[:n]


def case(name):
    def deco(f):
        CASES[name] = f
        return f
    return deco


class Tally:
    """Counts rounds. A round is bad if a command failed, or its result or the next run alone is wrong."""
    def __init__(self, name):
        self.d = dict(case=name, rounds=0, bad=0)
        self.kinds, self.msgs, self.t = collections.Counter(), collections.Counter(), collections.defaultdict(list)

    def round(self, runs, problems, **times):
        self.d["rounds"] += 1
        kinds = set(problems)
        for i, r in enumerate(runs, 1):
            if r.rc:
                kinds.add(f"command {i} exits {r.rc}")
            for m in lines(r):
                self.msgs[re.sub(r"pid ?= ?\d+", "pid=N", m)] += 1
        self.d["bad"] += bool(kinds)
        self.kinds.update(kinds)
        for i, r in enumerate(runs, 1):
            self.t[f"sec_{i}"].append(r.sec)
        self.t["both"].append(max(r.start + r.sec for r in runs) - runs[0].start)
        for k, v in times.items():
            self.t[k].append(v)

    def done(self, **more):
        self.d["kinds"] = dict(self.kinds)
        self.d["messages"] = dict(self.msgs.most_common(8))
        self.d["median_sec"] = {k: round(statistics.median(v), 2) for k, v in self.t.items()}
        self.d.update(more)
        print(json.dumps(self.d, ensure_ascii=False), flush=True)


def gaps():
    """The second start: in every other round 0 to 0.4 seconds after the first, else 0 to 2 seconds; always the same list."""
    r = random.Random(7)
    return [round(r.random() * (2 if i % 2 else 0.4), 3) for i in range(SKIP + ROUNDS)][SKIP:]


def pycmd(*a):
    return " ".join([sys.executable, *a])


LOCKF = "lockf -k build.lock" if shutil.which("lockf") else "flock build.lock"

# ---------------------------------------------------------------- make

def makefile(d, atomic=False, cc="$(CXX)"):
    gen = f"{sys.executable} gen.py who.txt > $@" + (".$$$$ && mv $@.$$$$ $@" if atomic else "")
    ar = "$(AR) rcs $@.$$$$ $^ && mv $@.$$$$ $@" if atomic else "$(AR) rcs $@ $^"
    link = "$(CXX) -o $@.$$$$ main.o libtwice.a && mv $@.$$$$ $@" if atomic else "$(CXX) -o $@ main.o libtwice.a"
    # -MF and -MT: otherwise the .d file names the temporary file, and a changed header is never seen again
    comp = f"{cc} -O0 -MMD " + ("-MF $*.d -MT $@ -c $< -o $@.$$$$ && mv $@.$$$$ $@" if atomic else "-c $< -o $@")
    objs = " ".join(f"f{i}.o" for i in range(1, N + 1))
    write(d + "/Makefile", f"""app: main.o libtwice.a
\t{link}
libtwice.a: {objs}
\t{ar}
config.h: who.txt gen.py
\t{gen}
%.o: %.cc config.h
\t{comp}
-include $(wildcard *.d)
clean:
\trm -f *.o *.d *.a app config.h
test: app
\t./app
""")


def make(*a):
    return ["make", f"-j{JOBS}", *a]


def after(d, who, cmd, app, idle=None):
    """The next run alone: does it succeed, is the program right, and right again after a header changed?"""
    bad = []
    r = run(cmd, d)
    if r.rc:
        bad.append("next run alone fails")
    w = says(app, who)
    if w:
        bad.append("still wrong after the next run alone: " + w)
    if idle:
        r = run(cmd, d)
        if not re.search(idle, r.out):
            bad.append("a second run alone still has work")
    time.sleep(1.05)
    write(d + "/common.h", "#pragma once\n#define FACTOR 3\n")
    r = run(cmd, d)
    got = run([app], BASE).out.strip() if os.path.exists(app) else ""
    if got != f"{who} 43":
        bad.append(f"changed header not picked up: {got!r}")
    write(d + "/common.h", "#pragma once\n#define FACTOR 2\n")
    return bad


def make_same(name, atomic=False, wrap=False, second="app", check=True):
    t = Tally(name)
    alone = []
    for i, g in enumerate(gaps()):
        sources(A, "a"); makefile(A, atomic)
        if i < 3:
            alone.append(must(make("app"), A).sec)
            must(make("clean"), A)
        c = make("app")
        c2 = make(second)
        if wrap:
            c, c2 = LOCKF.split() + c, LOCKF.split() + c2
        r1, r2 = two(c, A, c2, A, g)
        bad = []
        if r1.rc == 0 and r2.rc == 0:
            w = says(A + "/app", "a")
            if w:
                bad.append("both succeed, program wrong: " + w)
        bad += after(A, "a", make("app"), A + "/app", "up to date")
        t.round((r1, r2), bad)
    t.done(alone_sec=round(statistics.median(alone), 2))


@case("make-two-folders")
def _():
    t = Tally("make-two-folders")
    for _i in range(ROUNDS):
        for d, w in ((A, "a"), (B, "b")):
            sources(d, w); makefile(d)
        al = must(make("app"), A).sec
        must(make("clean"), A)
        rs = two(make("app"), A, make("app"), B)
        t.round(rs, [x for x in (says(A + "/app", "a"), says(B + "/app", "b")) if x], alone=al)
    t.done()


@case("make-same-folder")
def _():
    make_same("make-same-folder")


@case("make-app-beside-library")
def _():
    """The second make builds only the library, whose files compile even if the header isn't complete yet."""
    make_same("make-app-beside-library", second="libtwice.a")


@case("make-app-beside-library-atomic-rules")
def _():
    make_same("make-app-beside-library-atomic-rules", atomic=True, second="libtwice.a")


@case("make-same-folder-atomic-rules")
def _():
    make_same("make-same-folder-atomic-rules", atomic=True)


@case("make-same-folder-lock")
def _():
    make_same("make-same-folder-lock", wrap=True)


@case("make-build-beside-test")
def _():
    make_same("make-build-beside-test", second="test")


@case("make-build-beside-clean")
def _():
    t = Tally("make-build-beside-clean")
    for g in gaps():
        sources(A, "a"); makefile(A)
        rs = two(make("app"), A, make("clean"), A, 0.3 + g)
        t.round(rs, after(A, "a", make("app"), A + "/app", "up to date"))
    t.done()


def jobserver(tooln):
    """One pool of 2 places for two builds in two folders: a named pipe with one byte (make 4.4, ninja 1.13)."""
    name = tooln + "-shared-jobserver"
    t = Tally(name)
    peaks = {}
    for mode in ("without", "with"):
        peaks[mode] = []
        for _i in range(ROUNDS if mode == "with" else 3):
            write(BASE + "/cc.sh", f'echo + >> {BASE}/count; "$CXX" "$@"; s=$?; echo - >> {BASE}/count; exit $s\n')
            for d, w in ((A, "a"), (B, "b")):
                sources(d, w)
                (makefile if tooln == "make" else ninjafile)(d, cc=f"sh {BASE}/cc.sh")
            write(BASE + "/count", "")
            fifo = BASE + "/pool"
            wipe(fifo)
            os.mkfifo(fifo)
            fd = os.open(fifo, os.O_RDWR)
            os.write(fd, b"+")             # each build has one place of its own, the pool lends one more
            if mode == "with":
                env = {"MAKEFLAGS": f" -j3 --jobserver-auth=fifo:{fifo}"}
                c = ["make", "app"] if tooln == "make" else ["ninja"]
            else:
                env, c = {}, ([tooln, "-j3"] + (["app"] if tooln == "make" else []))
            rs = two(c, A, c, B, 0, env, env)
            n = peak = 0
            for x in read(BASE + "/count").split():
                n += 1 if x == "+" else -1
                peak = max(peak, n)
            peaks[mode].append(peak)
            left = len(os.read(fd, 10)) if select_ready(fd) else 0
            os.close(fd)
            bad = [x for x in (says(A + "/app", "a"), says(B + "/app", "b")) if x]
            if mode == "with":
                if left != 1:
                    bad.append(f"{left} places left in the pool instead of 1")
                t.round(rs, bad)
    t.done(most_compilers_at_once=peaks)


def select_ready(fd):
    import select
    return bool(select.select([fd], [], [], 0.2)[0])


@case("make-shared-jobserver")
def _():
    jobserver("make")

# ---------------------------------------------------------------- ninja

def ninjafile(d, cc="$cxx"):
    b = f"""ninja_required_version = 1.10
builddir = .
cxx = {ENV['CXX']}
rule gen
  command = {sys.executable} gen.py who.txt > $out
rule cc
  command = {cc} -O0 -MMD -MF $out.d -c $in -o $out
  depfile = $out.d
  deps = gcc
rule ar
  command = rm -f $out && {ENV['AR']} rcs $out $in
rule link
  command = $cxx -o $out $in
build config.h: gen who.txt | gen.py
"""
    for x in ["main"] + [f"f{i}" for i in range(1, N + 1)]:
        b += f"build {x}.o: cc {x}.cc || config.h\n"
    b += "build libtwice.a: ar " + " ".join(f"f{i}.o" for i in range(1, N + 1)) + "\n"
    b += "build app: link main.o libtwice.a\ndefault app\n"
    write(d + "/build.ninja", b)


def ninja(*a):
    return ["ninja", f"-j{JOBS}", *a]


@case("ninja-two-folders")
def _():
    t = Tally("ninja-two-folders")
    for _i in range(ROUNDS):
        for d, w in ((A, "a"), (B, "b")):
            sources(d, w); ninjafile(d)
        al = must(ninja(), A).sec
        must(ninja("-t", "clean"), A)
        rs = two(ninja(), A, ninja(), B)
        t.round(rs, [x for x in (says(A + "/app", "a"), says(B + "/app", "b")) if x], alone=al)
    t.done()


def ninja_same(name, wrap=False, prebuilt=False):
    t = Tally(name)
    logs = collections.Counter()
    for g in gaps():
        sources(A, "a"); ninjafile(A)
        if prebuilt:                      # both start from a finished build in which one header changed
            must(ninja(), A)
            time.sleep(1.05)
            write(A + "/common.h", "#pragma once\n#define FACTOR 2\n\n")
        c = ninja()
        if wrap:
            c = LOCKF.split() + c
        r1, r2 = two(c, A, c, A, g)
        bad = []
        if r1.rc == 0 and r2.rc == 0:
            w = says(A + "/app", "a")
            if w:
                bad.append("both succeed, program wrong: " + w)
        nxt = run(ninja(), A)
        for x in nxt.out.splitlines():
            if "warning" in x:
                logs[x.strip()] += 1
        if not wrap and "no work to do" not in nxt.out and r1.rc == 0 and r2.rc == 0:
            logs["next run alone builds again"] += 1
        bad += after(A, "a", ninja(), A + "/app", "no work to do")
        t.round((r1, r2), bad)
    t.done(next_run=dict(logs))


@case("ninja-same-folder")
def _():
    ninja_same("ninja-same-folder")


@case("ninja-same-folder-rebuild")
def _():
    ninja_same("ninja-same-folder-rebuild", prebuilt=True)


@case("ninja-same-folder-lock")
def _():
    ninja_same("ninja-same-folder-lock", wrap=True)


@case("ninja-stuck-repair")
def _():
    """After two ninjas at once: does a run alone settle, and what helps if it doesn't?"""
    for how in ("nothing", "ninja -t recompact", "rm .ninja_deps"):
        t = Tally("ninja-stuck-repair: " + how)
        for g in gaps():
            sources(A, "a"); ninjafile(A)
            two(ninja(), A, ninja(), A, g)
            r1 = run(ninja(), A)
            if how != "nothing":
                must(how, A)
            r2 = run(ninja(), A)
            r3 = run(ninja(), A)
            t.round((r1, r2, r3), [] if "no work to do" in r3.out else ["still builds in the third run alone"])
        t.done()


@case("ninja-shared-jobserver")
def _():
    jobserver("ninja")

# ---------------------------------------------------------------- cmake

def cmakefile(d, fetch=None, lock=False):
    objs = " ".join(f"f{i}.cc" for i in range(1, N + 1))
    f = ""
    if fetch:
        f = f"""include(FetchContent)
FetchContent_Declare(dep GIT_REPOSITORY {fetch} GIT_TAG main)
FetchContent_MakeAvailable(dep)
"""
    if lock:
        f = f.replace("FetchContent_MakeAvailable(dep)", """file(LOCK ${FETCHCONTENT_BASE_DIR} DIRECTORY TIMEOUT 600)
FetchContent_MakeAvailable(dep)
file(LOCK ${FETCHCONTENT_BASE_DIR} DIRECTORY RELEASE)""")
    write(d + "/CMakeLists.txt", f"""cmake_minimum_required(VERSION 3.20)
project(twice C CXX)
set(CMAKE_BUILD_TYPE Debug)
find_package(Threads)
include(CheckIncludeFileCXX)
check_include_file_cxx(sys/mman.h HAVE_MMAN)
{f}add_custom_command(OUTPUT config.h COMMAND {sys.executable} ${{CMAKE_SOURCE_DIR}}/gen.py ${{CMAKE_SOURCE_DIR}}/who.txt > config.h
  DEPENDS gen.py who.txt)
add_library(twice STATIC {objs} ${{CMAKE_BINARY_DIR}}/config.h)
target_include_directories(twice PUBLIC ${{CMAKE_BINARY_DIR}} ${{CMAKE_SOURCE_DIR}})
add_executable(app main.cc)
target_link_libraries(app twice)
enable_testing()
add_test(NAME good1 COMMAND app)
add_test(NAME good2 COMMAND ${{CMAKE_COMMAND}} -E sleep 1)
add_test(NAME bad COMMAND ${{CMAKE_COMMAND}} -E false)
""")


CONF = ["cmake", "-S", ".", "-B", "build"]


def cbuild():
    return ["cmake", "--build", "build", f"-j{JOBS}"]


def both_steps(gen=()):
    return f"cmake -S . -B build {' '.join(gen)} && cmake --build build -j{JOBS}"


@case("cmake-two-folders")
def _():
    t = Tally("cmake-two-folders")
    for _i in range(ROUNDS):
        for d, w in ((A, "a"), (B, "b")):
            sources(d, w); cmakefile(d)
        al = must(both_steps(), A).sec
        wipe(A + "/build")
        rs = two(both_steps(), A, both_steps(), B)
        t.round(rs, [x for x in (says(A + "/build/app", "a"), says(B + "/build/app", "b")) if x], alone=al)
    t.done()


def configure_same(name, prebuilt, second=None, env2=None):
    t = Tally(name)
    for g in gaps():
        sources(A, "a"); cmakefile(A)
        if prebuilt:
            must(CONF, A)
        rs = two(CONF, A, second or CONF, A, g)
        bad = []
        r = run(cbuild(), A)
        if r.rc:
            bad.append("the build afterwards fails")
        w = says(A + "/build/app", "a")
        if w:
            bad.append(w)
        r = run(CONF, A)
        if r.rc:
            bad.append("the next configure alone fails")
        t.round(rs, bad)
    t.done()


@case("cmake-configure-same-folder-first")
def _():
    configure_same("cmake-configure-same-folder-first", False)


@case("cmake-configure-same-folder-again")
def _():
    configure_same("cmake-configure-same-folder-again", True)


def cmake_same(name, gen=(), second=None, touch=False, dirs=None):
    t = Tally(name)
    for g in gaps():
        sources(A, "a"); cmakefile(A)
        must(CONF + list(gen), A)
        if touch:                          # CMakeLists.txt changed: each build configures again first
            must(cbuild(), A)
            time.sleep(1.05)
            write(A + "/CMakeLists.txt", read(A + "/CMakeLists.txt") + "\n# changed\n")
            write(A + "/common.h", "#pragma once\n#define FACTOR 2\n\n")
        rs = two(cbuild(), A, second or cbuild(), A, g)
        bad = []
        if not any(r.rc for r in rs):
            w = says(A + "/build/app", "a")
            if w:
                bad.append("both succeed, program wrong: " + w)
        t.round(rs, bad + after(A, "a", cbuild(), A + "/build/app"))
    t.done()


@case("cmake-build-same-folder-make")
def _():
    cmake_same("cmake-build-same-folder-make", ["-G", "Unix Makefiles"])


@case("cmake-build-same-folder-ninja")
def _():
    cmake_same("cmake-build-same-folder-ninja", ["-G", "Ninja"])


@case("cmake-build-same-folder-after-cmakelists-change")
def _():
    cmake_same("cmake-build-same-folder-after-cmakelists-change", ["-G", "Ninja"], touch=True)


@case("cmake-build-beside-configure")
def _():
    cmake_same("cmake-build-beside-configure", ["-G", "Unix Makefiles"], second=CONF)


@case("cmake-two-build-folders")
def _():
    """The remedy: one checkout, two build folders."""
    t = Tally("cmake-two-build-folders")
    for g in gaps():
        sources(A, "a"); cmakefile(A)
        rs = two(both_steps(), A, both_steps().replace("build", "build2").replace("--build2", "--build"), A, g)
        t.round(rs, [x for x in (says(A + "/build/app", "a"), says(A + "/build2/app", "a")) if x])
    t.done()


@case("ctest-same-folder")
def _():
    """One ctest with a failing test beside one with good tests; then --rerun-failed."""
    t = Tally("ctest-same-folder")
    sources(A, "a"); cmakefile(A)
    must(CONF, A); must(cbuild(), A)
    kinds = collections.Counter()
    for g in gaps():
        wipe(A + "/build/Testing")
        r1, r2 = two(["ctest", "-R", "bad|good2"], A + "/build", ["ctest", "-R", "good"], A + "/build", g / 2)
        again = run(["ctest", "--rerun-failed"], A + "/build")
        bad = []
        if r1.rc == 0 or r2.rc != 0:
            bad.append(f"exits {r1.rc} and {r2.rc} instead of failure and 0")
        if "bad" not in again.out:
            bad.append("--rerun-failed doesn't run the failed test")
            kinds[again.out.strip().splitlines()[-1][:120]] += 1
        log = read(A + "/build/Testing/Temporary/LastTest.log")
        if not all(f"Testing: {x}" in log for x in ("bad", "good1", "good2")):
            bad.append("LastTest.log lacks tests that ran")
        r1.rc = 0 if r1.rc else 1
        t.round((r1, r2), bad)
    t.done(rerun_says=dict(kinds))


def fetchcontent(name, lock=False, filled=False):
    """Two folders with the same FETCHCONTENT_BASE_DIR, empty at first unless filled."""
    dep = BASE + "/dep"
    wipe(dep)
    write(dep + "/CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\nproject(dep C)\nadd_library(dep STATIC dep.c)\n")
    write(dep + "/dep.c", "int dep(void) { return 1; }\n")
    for i in range(600):
        write(f"{dep}/data/{i}.txt", str(i) * 300)
    must("git init -q -b main . && git add . && git -c user.name=x -c user.email=x@example.invalid commit -q -m dep", dep)
    t = Tally(name)
    for g in gaps():
        for d, w in ((A, "a"), (B, "b")):
            sources(d, w); cmakefile(d, "file://" + dep, lock)
        wipe(BASE + "/deps")
        c = CONF + ["-DFETCHCONTENT_BASE_DIR=" + BASE + "/deps"]
        if filled:
            must(c, A); wipe(A + "/build")
        rs = two(c, A, c, B, g / 2)
        bad = []
        if len(glob.glob(BASE + "/deps/dep-src/data/*")) != 600:
            bad.append("the dependency is incomplete")
        for d in (A, B):
            if run(c, d).rc:
                bad.append("the next configure alone fails")
        t.round(rs, bad)
    t.done()


@case("cmake-shared-fetchcontent")
def _():
    fetchcontent("cmake-shared-fetchcontent")


@case("cmake-shared-fetchcontent-filled")
def _():
    fetchcontent("cmake-shared-fetchcontent-filled", filled=True)


@case("cmake-shared-fetchcontent-lock")
def _():
    fetchcontent("cmake-shared-fetchcontent-lock", lock=True)

# ---------------------------------------------------------------- ccache

def cc_make(d):
    makefile(d, cc="ccache $(CXX)")


def ccstats(env):
    s = json.loads(run(["ccache", "--print-stats", "--format=json"], BASE, env).out)
    return {k: s.get(k, 0) for k in ("direct_cache_hit", "preprocessed_cache_hit", "cache_miss", "cleanups_performed", "internal_error")}


def ccache_two(name, env=None, warm=False, beside=None, same=False):
    t = Tally(name)
    st = []
    for g in gaps():
        wipe(BASE + "/ccache")
        for d, w in ((A, "a"), (B, "b")):
            sources(d, w); cc_make(d)
            write(d + "/who.txt", "a\n")      # same content in both folders, as in two worktrees
        if warm:
            must(make("app"), A, env); must(make("clean"), A, env)
            run(["ccache", "-z"], BASE, env)
        if beside:
            rs = two(make("app"), A, beside, BASE, g, env, env)
            bad = [x for x in (says(A + "/app", "a"),) if x]
        else:
            rs = two(make("app"), A, make("app"), B, 0 if not same else g, env, env)
            bad = [x for x in (says(A + "/app", "a"), says(B + "/app", "a")) if x]
        st.append(ccstats(env))
        # does the cache give right objects to a build alone afterwards?
        must(make("clean"), A)
        r = run(make("app"), A, env)
        if r.rc or says(A + "/app", "a"):
            bad.append("the next build alone from this cache is wrong")
        t.round(rs, bad)
    t.done(stats_per_round=st[:4])


@case("ccache-two-folders-cold")
def _():
    ccache_two("ccache-two-folders-cold")


@case("ccache-two-folders-warm")
def _():
    ccache_two("ccache-two-folders-warm", warm=True)


@case("ccache-two-folders-debug")
def _():
    """With -g the folder's name is part of the key; what helps?"""
    for name, env in (("no setting", {}), ("base_dir only", {"CCACHE_BASEDIR": BASE}),
                      ("base_dir + hash_dir=false", {"CCACHE_BASEDIR": BASE, "CCACHE_NOHASHDIR": "1"})):
        t = Tally("ccache-two-folders-debug: " + name)
        st, where = [], collections.Counter()
        for _i in range(max(3, ROUNDS // 3)):
            wipe(BASE + "/ccache")
            for d in (A, B):
                sources(d, "a"); cc_make(d)
                write(d + "/Makefile", read(d + "/Makefile").replace("-O0", "-g -O0"))
            r1 = must(make("app"), A, env)
            run(["ccache", "-z"], BASE, env)
            r2 = must(make("app"), B, env)
            st.append(ccstats(env))
            dump = subprocess.run(["grep", "-c", A, B + "/f1.o"], capture_output=True, text=True).stdout.strip()
            where["b/f1.o names folder a" if dump != "0" else "b/f1.o names only its own folder"] += 1
            t.round((r1, r2), [])
        t.done(stats_of_second=st[:3], debug_info=dict(where))


@case("ccache-small-cache-cleanup")
def _():
    ccache_two("ccache-small-cache-cleanup", {"CCACHE_MAXSIZE": "300k"})


@case("ccache-build-beside-clear")
def _():
    ccache_two("ccache-build-beside-clear", beside="for i in 1 2 3 4 5 6 7 8 9 10; do ccache -C >/dev/null || exit 1; sleep 0.3; done", warm=True)

# ---------------------------------------------------------------- meson

def mesonfile(d, wrap=None):
    objs = ", ".join(f"'f{i}.cc'" for i in range(1, N + 1))
    w = ""
    if wrap:
        write(d + "/subprojects/dep.wrap", f"[wrap-git]\nurl = {wrap}\nrevision = main\ndepth = 1\n")
        w = "subproject('dep')\n"
    write(d + "/meson.build", f"""project('twice', 'cpp', default_options: ['buildtype=debug', 'cpp_std=c++17'])
{w}conf = custom_target('config', output: 'config.h', input: ['gen.py', 'who.txt'],
  command: [find_program('{sys.executable}'), '@INPUT@'], capture: true)
lib = static_library('twice', {objs}, conf)
app = executable('app', 'main.cc', conf, link_with: lib)
test('good', app)
test('slow', find_program('sleep'), args: ['1'])
test('bad', find_program('false'), suite: 'broken')
""")


MSETUP = ["meson", "setup", "build"]


def mbuild():
    return ["meson", "compile", "-C", "build", "-j", str(JOBS)]


@case("meson-two-folders")
def _():
    t = Tally("meson-two-folders")
    c = f"meson setup build && meson compile -C build -j {JOBS}"
    for _i in range(ROUNDS):
        for d, w in ((A, "a"), (B, "b")):
            sources(d, w); mesonfile(d)
        al = must(c, A).sec
        wipe(A + "/build")
        rs = two(c, A, c, B)
        t.round(rs, [x for x in (says(A + "/build/app", "a"), says(B + "/build/app", "b")) if x], alone=al)
    t.done()


@case("meson-setup-same-folder")
def _():
    t = Tally("meson-setup-same-folder")
    for g in gaps():
        sources(A, "a"); mesonfile(A)
        rs = two(MSETUP, A, MSETUP, A, g)
        bad = []
        if run(mbuild(), A).rc:
            bad.append("the build afterwards fails")
        w = says(A + "/build/app", "a")
        t.round(rs, bad + ([w] if w else []))
    t.done()


def meson_same(name, second, prebuilt=False):
    t = Tally(name)
    for g in gaps():
        sources(A, "a"); mesonfile(A)
        must(MSETUP, A)
        rs = two(mbuild(), A, second, A, g)
        bad = []
        if not any(r.rc for r in rs):
            w = says(A + "/build/app", "a")
            if w:
                bad.append("both succeed, program wrong: " + w)
        t.round(rs, bad + after(A, "a", mbuild(), A + "/build/app"))
    t.done()


@case("meson-compile-same-folder")
def _():
    meson_same("meson-compile-same-folder", mbuild())


@case("meson-compile-beside-reconfigure")
def _():
    meson_same("meson-compile-beside-reconfigure", ["meson", "setup", "--reconfigure", "build"])


@case("meson-compile-beside-test")
def _():
    meson_same("meson-compile-beside-test", ["meson", "test", "-C", "build", "--no-suite", "broken"])


@case("meson-test-same-folder")
def _():
    t = Tally("meson-test-same-folder")
    sources(A, "a"); mesonfile(A)
    must(MSETUP, A); must(mbuild(), A)
    for g in gaps():
        r1, r2 = two(["meson", "test", "-C", "build", "--no-rebuild", "bad", "slow"], A,
                     ["meson", "test", "-C", "build", "--no-rebuild", "good", "slow"], A, g / 2)
        bad = []
        if r1.rc == 0 or r2.rc != 0:
            bad.append(f"exits {r1.rc} and {r2.rc} instead of failure and 0")
        names = re.findall(r'"name": "(?:twice:)?([^"]+)"', read(A + "/build/meson-logs/testlog.json"))
        if "bad" not in " ".join(names):
            bad.append("testlog.json lacks the failed test")
        r1.rc = 0 if r1.rc else 1
        t.round((r1, r2), bad)
    t.done()


@case("meson-two-build-folders-subproject")
def _():
    """One checkout, two build folders set up at once, and a subproject that has to be fetched first."""
    dep = BASE + "/mdep"
    wipe(dep)
    write(dep + "/meson.build", "project('dep', 'cpp')\n")
    for i in range(600):
        write(f"{dep}/data/{i}.txt", str(i) * 300)
    must("git init -q -b main . && git add . && git -c user.name=x -c user.email=x@example.invalid commit -q -m dep", dep)
    t = Tally("meson-two-build-folders-subproject")
    for g in gaps():
        sources(A, "a"); mesonfile(A, "file://" + dep)
        rs = two(MSETUP, A, ["meson", "setup", "build2"], A, g / 2)
        bad = []
        for b in ("build", "build2"):
            if run(["meson", "setup", "--reconfigure", b], A).rc:
                bad.append("the next setup alone fails")
        t.round(rs, bad)
    t.done()

# ---------------------------------------------------------------- bazel

BZ = ["bazel"]


def bazelfiles(d):
    srcs = ", ".join(f'"f{i}.cc"' for i in range(1, N + 1))
    write(d + "/MODULE.bazel", 'module(name = "twice")\nbazel_dep(name = "rules_cc", version = "0.2.17")\n')
    write(d + "/.bazelrc", "common --spawn_strategy=local --lockfile_mode=off\nbuild --action_env=SDKROOT --host_action_env=SDKROOT\n")
    write(d + "/BUILD.bazel", f"""load("@rules_cc//cc:defs.bzl", "cc_binary", "cc_library", "cc_test")
genrule(name = "config", srcs = ["gen.py", "who.txt"], outs = ["config.h"],
        cmd = "{sys.executable} $(location gen.py) $(location who.txt) > $@")
cc_library(name = "twice", srcs = [{srcs}, "config.h"], hdrs = ["common.h"])
cc_binary(name = "app", srcs = ["main.cc", "config.h"], deps = [":twice"])
cc_test(name = "check", srcs = ["main.cc", "config.h"], deps = [":twice"])
""")


def bazel_home():
    write(ENV["HOME"] + "/.bazelrc", f"startup --output_user_root={BASE}/bz\nstartup --max_idle_secs=600\n")
    ENV["BAZEL_USE_CPP_ONLY_TOOLCHAIN"] = "1"


def bbuild(*a):
    return BZ + ["build", f"--jobs={JOBS}", "//:app", *a]


def bazel_warm():
    for d, w in ((A, "a"), (B, "b")):
        sources(d, w); bazelfiles(d)
        must(bbuild(), d)


def server(d):
    pid = run(BZ + ["info", "server_pid"], d).out.strip().splitlines()[-1]
    try:
        kb = subprocess.run(["ps", "-o", "rss=", "-p", pid], capture_output=True, text=True).stdout.strip()
    except PermissionError:              # ps may not be started in a macOS sandbox
        return pid, None
    return pid, round(int(kb or 0) / 1024)


def shutdown():
    for d in (A, B):
        if os.path.exists(d + "/MODULE.bazel"):
            run(BZ + ["shutdown"], d)


@case("bazel-two-folders")
def _():
    bazel_home(); bazel_warm()
    t = Tally("bazel-two-folders")
    try:
        for _i in range(ROUNDS):
            must(BZ + ["clean"], A); must(BZ + ["clean"], B)
            al = must(bbuild(), A).sec
            must(BZ + ["clean"], A)
            rs = two(bbuild(), A, bbuild(), B)
            t.round(rs, [x for x in (says(A + "/bazel-bin/app", "a"), says(B + "/bazel-bin/app", "b")) if x], alone=al)
        sa, sb = server(A), server(B)
        t.done(servers_mb=[sa[1], sb[1]], same_server=sa[0] == sb[0])
    finally:
        shutdown()


@case("bazel-two-folders-first-start")
def _():
    """Nothing there yet: both unpack bazel and start a server."""
    bazel_home()
    t = Tally("bazel-two-folders-first-start")
    for g in gaps():
        for d, w in ((A, "a"), (B, "b")):
            sources(d, w); bazelfiles(d)
        shutdown_root = BASE + "/bz"
        wipe(shutdown_root)
        try:
            rs = two(BZ + ["info", "release"], A, BZ + ["info", "release"], B, g / 5)
            t.round(rs, [])
        finally:
            shutdown()
    t.done()


def bazel_same(name, second, first=None, d2=None):
    bazel_home(); bazel_warm()
    t = Tally(name)
    try:
        for g in gaps():
            must(BZ + ["clean"], A)
            rs = two(first or bbuild(), A, second, A, 0.3 + g)
            bad = []
            w = says(A + "/bazel-bin/app", "a")
            if w and "clean" not in second:
                bad.append(w)
            r = run(bbuild(), A)
            w = says(A + "/bazel-bin/app", "a")
            if r.rc or w:
                bad.append("next build alone: " + (w or "fails"))
            t.round(rs, bad)
        t.done()
    finally:
        shutdown()


@case("bazel-same-folder")
def _():
    bazel_same("bazel-same-folder", bbuild())


@case("bazel-same-folder-noblock")
def _():
    bazel_same("bazel-same-folder-noblock", ["bazel", "--noblock_for_lock", "build", f"--jobs={JOBS}", "//:app"])


@case("bazel-build-beside-test")
def _():
    bazel_same("bazel-build-beside-test", BZ + ["test", f"--jobs={JOBS}", "//:check"])


@case("bazel-build-beside-query")
def _():
    bazel_same("bazel-build-beside-query", BZ + ["query", "//..."])


@case("bazel-same-folder-other-startup-option")
def _():
    """The second command has another startup option, as an editor or a script often does."""
    bazel_same("bazel-same-folder-other-startup-option", ["bazel", "--host_jvm_args=-Xmx900m", "build", f"--jobs={JOBS}", "//:app"])


@case("bazel-same-folder-own-output-base")
def _():
    bazel_same("bazel-same-folder-own-output-base",
               ["bazel", f"--output_base={BASE}/bz/second", "build", f"--jobs={JOBS}", "--symlink_prefix=second-", "//:app"])
    run(["bazel", f"--output_base={BASE}/bz/second", "shutdown"], A)


@case("bazel-shared-disk-cache")
def _():
    bazel_home(); bazel_warm()
    t = Tally("bazel-shared-disk-cache")
    hits = collections.Counter()
    try:
        for _i in range(ROUNDS):
            must(BZ + ["clean"], A); must(BZ + ["clean"], B)
            wipe(BASE + "/disk")
            c = bbuild("--disk_cache=" + BASE + "/disk")
            rs = two(c, A, c, B)
            bad = [x for x in (says(A + "/bazel-bin/app", "a"), says(B + "/bazel-bin/app", "b")) if x]
            must(BZ + ["clean"], B)
            r = run(c, B)
            if r.rc or says(B + "/bazel-bin/app", "b"):
                bad.append("the next build alone from this cache is wrong")
            m = re.search(r"(\d+) disk cache hit", r.out)
            hits[m.group(0) if m else "no hits"] += 1
            t.round(rs, bad)
        t.done(next_alone=dict(hits))
    finally:
        shutdown()


def main():
    global ROUNDS, JOBS, SKIP
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--skip", type=int, default=0, help="leave out the first rounds, to split a case into short pieces")
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--keep", action="store_true")
    p.add_argument("--list", action="store_true")
    p.add_argument("cases", nargs="*")
    a = p.parse_args()
    try:
        if a.list:
            print("\n".join(CASES))
            return
        ROUNDS, JOBS, SKIP = a.rounds, a.jobs, a.skip
        names = [c for c in CASES if not a.cases or c in a.cases or c.split("-")[0] in a.cases]
        if not names:
            raise SystemExit("no such case; see --list")
        setup_env()
        for c in names:
            try:
                CASES[c]()
            except (SystemExit, Exception) as e:
                print(json.dumps(dict(case=c, not_measured=str(e)[-1500:])), flush=True)
    finally:
        if os.path.exists(BASE + "/bz"):
            shutdown()
        if a.keep:
            print("kept:", BASE, file=sys.stderr)
        else:
            subprocess.run(["chmod", "-R", "u+w", BASE], stderr=subprocess.DEVNULL)
            if os.path.exists(MARK):
                shutil.rmtree(BASE, ignore_errors=True)


if __name__ == "__main__":
    main()
