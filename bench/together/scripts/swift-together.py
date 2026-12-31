#!/usr/bin/env python3
"""What happens when Swift's tools run twice at the same time?

    python3 swift-together.py [--rounds 10] [--keep] CASE [CASE ...]
    python3 swift-together.py --list

Makes a new temporary folder with a small package (two copies, A and B, whose
programs print A and B), a package they depend on, and a HOME and TMPDIR of its
own; runs each case there and prints one JSON line per case. Deletes only that
folder. Nothing is downloaded; the package comes from this script on 127.0.0.1:PORT
(default 8800). macOS with Xcode or the command line tools.
SWIFTLINT and SWIFTFORMAT name the two programs if they are not on PATH.
SWIFT_JOBS limits the compiler's jobs (default 2).
"""
import argparse, collections, http.server, json, os, re, shutil, statistics, subprocess, sys, tempfile, threading, time

BASE = os.path.realpath(tempfile.mkdtemp(prefix="swift-together-"))
MARK = os.path.join(BASE, ".made-by-swift-together")
open(MARK, "w").close()
A, B = BASE + "/a", BASE + "/b"
HOME, TMP, TMP2 = BASE + "/home", BASE + "/t", BASE + "/t2"
JOBS = os.environ.get("SWIFT_JOBS", "2")
LINT = os.environ.get("SWIFTLINT", "swiftlint")
FORMAT = os.environ.get("SWIFTFORMAT", "swiftformat")
SPM = ["--disable-sandbox", "-j", JOBS]
ENV = dict(os.environ, HOME=HOME, CFFIXED_USER_HOME=HOME, TMPDIR=TMP + "/",
           XDG_CACHE_HOME=HOME + "/.cache", XDG_CONFIG_HOME=HOME + "/.config")
ROUNDS = 10
PORT = int(os.environ.get("PORT", "8800"))


def wipe(path):
    """Delete a folder, but only below the temporary folder this script made."""
    path = os.path.realpath(path)
    if not (os.path.exists(MARK) and path.startswith(BASE + os.sep)):
        raise SystemExit("refusing to delete " + path)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
        if os.path.exists(path):
            time.sleep(0.5)
            shutil.rmtree(path)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def git(folder, *args):
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false",
                    *args], cwd=folder, env=ENV, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def dependency():
    d = BASE + "/dep"
    write(d + "/Package.swift", """// swift-tools-version:5.9
import PackageDescription
let package = Package(name: "dep", products: [.library(name: "Dep", targets: ["Dep"])], targets: [.target(name: "Dep")])
""")
    for i in range(30):
        write(d + f"/Sources/Dep/D{i}.swift", f"import Foundation\npublic struct D{i}: Codable {{ public var a = {i}; public init() {{}} }}\n")
    git(d, "init", "-q")
    git(d, "add", ".")
    git(d, "commit", "-qm", "one")
    git(d, "tag", "1.0.0")
    # SwiftPM keeps packages from an address in its shared cache, but not those from a folder: so serve it.
    git(BASE, "clone", "-q", "--bare", d, BASE + "/www/dep.git")
    git(BASE + "/www/dep.git", "update-server-info")

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a):
            super().__init__(*a, directory=BASE + "/www")

        def do_GET(self):
            time.sleep(0.1)  # a server on the internet doesn't answer at once either
            super().do_GET()

        def log_message(self, *a):
            pass

    class Server(http.server.ThreadingHTTPServer):
        def handle_error(self, *a):
            pass  # git hangs up early now and then
    server = Server(("127.0.0.1", PORT), Quiet)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def package(folder, who, files=60):
    write(folder + "/Package.swift", f"""// swift-tools-version:5.9
import PackageDescription
let package = Package(
    name: "twice",
    dependencies: [.package(url: "http://127.0.0.1:{PORT}/dep.git", from: "1.0.0")],
    targets: [
        .target(name: "Lib", dependencies: [.product(name: "Dep", package: "dep")]),
        .executableTarget(name: "twice", dependencies: ["Lib"]),
        .testTarget(name: "LibTests", dependencies: ["Lib"]),
    ]
)
""")
    for i in range(files):
        write(folder + f"/Sources/Lib/F{i}.swift", f"""import Dep
import Foundation

public struct Item{i}: Codable, Hashable {{
    public var name: String = "{who}"
    public var numbers: [Int] = [1, 2, 3]
    public init() {{}}
    public func total() -> Int {{ numbers.map {{ $0 * {i} }}.filter {{ $0 > 1 }}.reduce(0, +) }}
}}
""")
    who_file(folder, who)
    write(folder + "/Sources/twice/main.swift", """import Foundation
import Lib
print(who())
if CommandLine.arguments.contains("serve") { Thread.sleep(forTimeInterval: 6) }
""")
    write(folder + "/Tests/LibTests/LibTests.swift", f"""import XCTest
@testable import Lib
final class LibTests: XCTestCase {{
    func testWho() {{
        XCTAssertTrue(who().hasPrefix("{who}"))
        Thread.sleep(forTimeInterval: 3)
    }}
}}
""")


def who_file(folder, text):
    write(folder + "/Sources/Lib/Who.swift", f'public func who() -> String {{ "{text}" }}\n')


class Run:
    def __init__(self, args, cwd, env=None, delay=0.0):
        self.args, self.cwd, self.delay = args, cwd, delay
        self.env = dict(ENV, **(env or {}))
        self.code = self.secs = self.end = None
        self.lines, self.out, self.err = [], "", ""

    def start(self):
        def work():
            time.sleep(self.delay)
            t0 = time.monotonic()
            p = subprocess.Popen(self.args, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            got = {}
            def read(name, pipe):
                got[name] = b""
                while True:
                    piece = os.read(pipe.fileno(), 65536)
                    if not piece:
                        return
                    got[name] += piece
                    self.lines.append((time.monotonic() - t0, piece.decode(errors="replace")))
            ts = [threading.Thread(target=read, args=x) for x in (("o", p.stdout), ("e", p.stderr))]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.code = p.wait()
            self.end = time.monotonic()
            self.secs = self.end - t0
            self.out, self.err = got["o"].decode(errors="replace"), got["e"].decode(errors="replace")
        self.thread = threading.Thread(target=work)
        self.thread.start()
        return self

    def join(self):
        self.thread.join()
        return self

    @property
    def all(self):
        return self.out + self.err


def together(*runs):
    t0 = time.monotonic()
    [r.start() for r in runs]
    [r.join() for r in runs]
    return time.monotonic() - t0


def alone(args, cwd, env=None):
    return Run(args, cwd, env).start().join()


WAIT = "Another instance of SwiftPM"


def binary(folder, scratch=".build", conf="debug"):
    p = f"{folder}/{scratch}/{conf}/twice"
    if not os.path.exists(p):
        return "missing"
    r = subprocess.run([p], env=ENV, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else f"exit {r.returncode}"


def errors(r):
    found = [l.strip() for l in r.all.splitlines() if re.search(r"error|fatal|corrupt|unable|failed", l, re.I)]
    return [re.sub(re.escape(BASE), "<tmp>", l)[:300] for l in found[:3]]


class Tally:
    def __init__(self, case):
        self.case, self.bad, self.rounds = case, 0, 0
        self.notes, self.nums = collections.Counter(), collections.defaultdict(list)
        self.said = collections.Counter()

    def round(self, problems, **nums):
        self.rounds += 1
        self.bad += bool(problems)
        for p in problems:
            self.notes[p] += 1
        for k, v in nums.items():
            self.nums[k].append(v)

    def show(self):
        print(json.dumps({"case": self.case, "rounds": self.rounds, "bad": self.bad,
                          "median": {k: round(statistics.median(v), 2) for k, v in self.nums.items()},
                          "max": {k: round(max(v), 2) for k, v in self.nums.items()},
                          "said": dict(self.said.most_common(4)), "problems": dict(self.notes.most_common(8))}),
              flush=True)


def fresh(*folders, cache=False):
    for f in folders:
        wipe(f + "/.build")
    if cache:
        wipe(HOME)
        os.makedirs(HOME)


def build(folder, *more, env=None, delay=0.0):
    return Run(["swift", "build", *SPM, *more], folder, env, delay)


def judged(t, runs, wants, **nums):
    problems = []
    for i, r in enumerate(runs):
        if r.code:
            problems.append(f"run {i + 1} exit {r.code}")
            problems += errors(r)
        for l in r.all.splitlines():
            if WAIT in l:
                t.said[re.sub(r"PID: \d+", "PID: N", l.replace(BASE, "<tmp>"))[:260]] += 1
                nums["waiting_runs"] = nums.get("waiting_runs", 0) + 1
            elif re.search(r"warning: .*(cache|lock|dep)", l):
                t.said[l.replace(BASE, "<tmp>")[:260]] += 1
    for got, want in wants:
        if got != want:
            problems.append(f"program says {got}, not {want}")
    nums.setdefault("waiting_runs", 0)
    t.round(problems, **nums)


def spm_two_folders(cold, env2=None):
    t = Tally("spm-two-folders-" + ("cold" if cold else "warm") + ("-other-tmpdir" if env2 else ""))
    for i in range(ROUNDS):
        if cold:
            fresh(A, B, cache=True)
        else:
            who_file(A, f"A{i}x"); who_file(B, f"B{i}x")
        wa, wb = ("A", "B") if cold else (f"A{i}x", f"B{i}x")
        if cold:
            who_file(A, "A"); who_file(B, "B")
        if i < 3:
            one_after_other = sum(alone(build(f).args, f).secs for f in (A, B))
        if cold:
            fresh(A, B, cache=True)
        else:
            who_file(A, f"A{i}y"); who_file(B, f"B{i}y"); wa, wb = f"A{i}y", f"B{i}y"
        runs = [build(A), build(B, env=env2)]
        wall = together(*runs)
        after = alone(build(A).args, A)
        kept = HOME + "/Library/Caches/org.swift.swiftpm/repositories"
        judged(t, runs + [after], [(binary(A), wa), (binary(B), wb)], one_after_other=one_after_other, together=wall,
               packages_in_shared_cache=len(os.listdir(kept)) if os.path.isdir(kept) else 0)
    t.show()


def spm_same_folder(name, second=(), env2=None, cold=True, scratch=None, flag=()):
    t = Tally(name)
    if not cold:
        alone(build(A).args, A)
    for i in range(ROUNDS):
        want = f"A{i} " + "x" * i
        who_file(A, want.strip())
        if cold:
            fresh(A)
            if scratch:
                wipe(f"{A}/{scratch}")
        runs = [build(A, *flag), build(A, *second, *flag, env=env2, delay=0.3)]
        wall = together(*runs)
        after = alone(build(A).args, A)
        wants = [(binary(A), want.strip())]
        if scratch:
            wants.append((binary(A, scratch), want.strip()))
        first_words = next((s for s, l in runs[1].lines if WAIT in l), 0)
        judged(t, runs + [after], wants, first=runs[0].secs, second=runs[1].secs, message_after=first_words, together=wall)
    t.show()


def spm_test_beside_build():
    """Is the lock held while the tests run (3 seconds), or only while they are built?"""
    t = Tally("spm-test-beside-build")
    who_file(A, "A")
    alone(["swift", "build", "--build-tests", *SPM], A)
    for _ in range(ROUNDS):
        runs = [Run(["swift", "test", *SPM], A), build(A, delay=1.5)]
        wall = together(*runs)
        judged(t, runs, [], test=runs[0].secs, build=runs[1].secs, together=wall)
    solo = alone(build(A).args, A)
    t.nums["build_alone"].append(solo.secs)
    t.show()


def spm_test_two_folders():
    t = Tally("spm-test-two-folders")
    [alone(["swift", "build", "--build-tests", *SPM], f) for f in (A, B)]
    for i in range(ROUNDS):
        who_file(A, f"A{i}"); who_file(B, f"B{i}")
        if i < 3:
            s = [alone(["swift", "test", *SPM], f) for f in (A, B)]
        who_file(A, f"A{i}y"); who_file(B, f"B{i}y")
        runs = [Run(["swift", "test", *SPM], A), Run(["swift", "test", *SPM], B)]
        wall = together(*runs)
        judged(t, runs, [], one_after_other=sum(r.secs for r in s), together=wall)
        for r in runs:
            if "Executed 1 test, with 0 failures" not in r.all:
                t.notes["no 'Executed 1 test' line"] += 1
    t.show()


def spm_run_beside_build():
    """A program started by 'swift run' that goes on for 6 seconds: does a build wait for it?"""
    t = Tally("spm-run-beside-build")
    who_file(A, "A")
    alone(build(A).args, A)
    for _ in range(ROUNDS):
        runs = [Run(["swift", "run", *SPM, "twice", "serve"], A), build(A, delay=3)]
        together(*runs)
        judged(t, runs, [], run=runs[0].secs, build=runs[1].secs)
    t.show()


def spm_stdout():
    """Does the waiting message get into output that scripts read?"""
    t = Tally("spm-show-bin-path-while-building")
    for i in range(ROUNDS):
        fresh(A)
        runs = [build(A), Run(["swift", "build", "--show-bin-path"], A, delay=0.5),
                Run(["swift", "package", "describe", "--type", "json"], A, delay=0.5)]
        together(*runs)
        judged(t, runs, [], show_bin_path=runs[1].secs, describe=runs[2].secs)
        if WAIT in runs[1].out or WAIT in runs[2].out:
            t.notes["message in stdout"] += 1
    t.show()


BAD = """import Foundation
class  c%d {
  var x:Int=0 ;  var  y : Int = 1
  func f( a:Int,b :Int )->Int{
      let v = a as! Int
      if (a>b) {return a }else{ return  b;}
  }
  func g()  {
    let list=[1,2,3,]
    for i in list{ print( i ) } 
  }

}
"""


def messy(folder, files=150, repeat=25):
    wipe(folder)
    for i in range(files):
        write(f"{folder}/Sources/M{i}.swift", "".join(BAD % (i * 1000 + k) for k in range(repeat)))
    write(folder + "/.swift-version", "6.0\n")


def content(folder):
    out = {}
    for d, _, names in os.walk(folder):
        for n in names:
            if n.endswith(".swift"):
                with open(os.path.join(d, n), errors="replace") as f:
                    out[os.path.relpath(os.path.join(d, n), folder)] = f.read()
    return out


def lint_cmd(*more):
    return [LINT, "lint", "--quiet", *more]


def violations(r):
    return sorted(l for l in r.out.splitlines() if ".swift:" in l)


def lint_twice(name, same, fix=False):
    t = Tally(name)
    messy(A); messy(B)
    cache = ["--no-cache"] if fix else []
    base = {f: violations(alone(lint_cmd("--no-cache"), f)) for f in (A, B)}
    for _ in range(ROUNDS):
        wipe(HOME + "/Library/Caches/SwiftLint")
        folders = (A, A) if same else (A, B)
        s = alone(lint_cmd(*cache), A)
        wipe(HOME + "/Library/Caches/SwiftLint")
        runs = [Run(lint_cmd(*cache), f) for f in folders]
        wall = together(*runs)
        after = alone(lint_cmd(), A)
        problems = []
        for r, f in zip(runs + [after], folders + (A,)):
            if violations(r) != base[f]:
                problems.append("other findings than alone")
            if r.code != 2:
                problems.append(f"exit {r.code}, alone 2")
        t.round(problems, alone=s.secs, together=wall, cached=after.secs)
    t.show()


def lint_stale(name, how):
    """Files are repaired while 'swiftlint lint' runs. Does a later run, alone, still report the old findings?"""
    t = Tally(name)
    options = ["--no-cache"] if how == "no-cache" else []
    clean = "".join(f"/// Says {k}.\nfunc hello{k}() {{\n    print({k})\n}}\n\n" for k in range(75))[:-1]

    def start():
        messy(A)
        if how == "worse":
            for k in range(150):
                write(f"{A}/Sources/M{k}.swift", clean)
    start()
    usual = statistics.median(alone(lint_cmd("--no-cache"), A).secs for _ in range(3))
    for i in range(ROUNDS):
        start()
        wipe(HOME + "/Library/Caches")
        r = Run(lint_cmd(*options), A).start()
        time.sleep(usual * (0.3 + 0.4 * i / max(1, ROUNDS - 1)))
        if how == "swiftformat":
            alone([FORMAT, "."], A)
        else:
            for k in range(150):
                write(f"{A}/Sources/M{k}.swift", clean + "let a = b as! Int\n" if how == "worse" else "// repaired\n")
        overlapped = r.thread.is_alive()
        r.join()
        truth = violations(alone(lint_cmd("--no-cache"), A))
        run = alone(lint_cmd(*options), A)
        later = violations(run)
        if how == "worse" and not later:
            t.notes[f"says nothing at all, exit {run.code}"] += 1
        again = violations(alone(lint_cmd(*options), A))
        wrong = {l.split(":")[0] for l in set(later) ^ set(truth)}
        t.round(["a later run alone gives old findings"] if later != truth else [], overlapped=int(overlapped),
                files_wrong=len(wrong), still_wrong_next_time=int(again != truth))
    t.show()


def rewrite(name, first, second, same=True, code=(0,)):
    """Two commands that rewrite files: same result as one after the other?"""
    t = Tally(name)
    for _ in range(ROUNDS):
        messy(B); wipe(HOME + "/Library/Caches")
        s = [alone(first, B)]
        only = [content(B)]
        s.append(alone(second, B))
        want = content(B)
        messy(B); alone(second, B)
        only.append(content(B))
        messy(B); alone(second, B); alone(first, B)
        other = content(B)
        messy(A); messy(B); wipe(HOME + "/Library/Caches")
        runs = [Run(first, A), Run(second, A if same else B)]
        wall = together(*runs)
        problems = [f"exit {r.code}" for r in runs if r.code not in code]
        got = content(A)
        unlike = sum(1 for k in want if got.get(k) not in (want[k], other[k]))
        lost = sum(1 for k in want if got.get(k) not in (want[k], other[k]) and got.get(k) in (only[0][k], only[1][k]))
        broken = sum(1 for k in got if got[k].count("func f(") != 25)
        if not same and content(B) != want:
            problems.append("B differs from a run alone")
        if unlike:
            problems.append("files differ from both orders")
        after = [alone(first, A), alone(second, A)]
        healed = content(A)
        t.round(problems, one_after_other=sum(r.secs for r in s), together=wall, files_unlike=unlike,
                files_as_if_one_had_not_run=lost,
                files_broken=broken, files_unlike_after_running_again=sum(1 for k in want if healed[k] not in (want[k], other[k])))
    t.show()


SF = [FORMAT, "."]
FIX = [LINT, "lint", "--fix", "--quiet"]
APPLE = ["swift", "format", "-i", "-r", "-p", "."]
CASES = {
    "spm-two-folders-cold": lambda: spm_two_folders(True),
    "spm-two-folders-warm": lambda: spm_two_folders(False),
    "spm-two-folders-cold-other-tmpdir": lambda: spm_two_folders(True, {"TMPDIR": TMP2 + "/"}),
    "spm-same-folder": lambda: spm_same_folder("spm-same-folder"),
    "spm-debug-beside-release": lambda: spm_same_folder("spm-debug-beside-release", ("-c", "release")),
    "spm-scratch-path": lambda: spm_same_folder("spm-scratch-path", ("--scratch-path", ".build-two"), scratch=".build-two"),
    "spm-other-tmpdir": lambda: spm_same_folder("spm-other-tmpdir", env2={"TMPDIR": TMP2 + "/"}),
    "spm-other-tmpdir-warm": lambda: spm_same_folder("spm-other-tmpdir-warm", env2={"TMPDIR": TMP2 + "/"}, cold=False),
    "spm-ignore-lock": lambda: spm_same_folder("spm-ignore-lock", ("--ignore-lock",)),
    "spm-test-two-folders": spm_test_two_folders,
    "spm-test-beside-build": spm_test_beside_build,
    "spm-run-beside-build": spm_run_beside_build,
    "spm-stdout": spm_stdout,
    "lint-two-folders": lambda: lint_twice("lint-two-folders", False),
    "lint-same-folder": lambda: lint_twice("lint-same-folder", True),
    "lint-edit": lambda: lint_stale("lint-edit", "edit"),
    "lint-edit-worse": lambda: lint_stale("lint-edit-worse", "worse"),
    "lint-edit-no-cache": lambda: lint_stale("lint-edit-no-cache", "no-cache"),
    "lint-beside-swiftformat": lambda: lint_stale("lint-beside-swiftformat", "swiftformat"),
    "lint-fix-twice": lambda: rewrite("lint-fix-twice", FIX, FIX),
    "lint-fix-two-folders": lambda: rewrite("lint-fix-two-folders", FIX, FIX, same=False),
    "swiftformat-two-folders": lambda: rewrite("swiftformat-two-folders", SF, SF, same=False),
    "swiftformat-same-folder": lambda: rewrite("swiftformat-same-folder", SF, SF),
    "swiftformat-beside-lint-fix": lambda: rewrite("swiftformat-beside-lint-fix", SF, FIX),
    "swift-format-two-folders": lambda: rewrite("swift-format-two-folders", APPLE, APPLE, same=False),
    "swift-format-same-folder": lambda: rewrite("swift-format-same-folder", APPLE, APPLE),
}


def main():
    global ROUNDS
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cases", nargs="*")
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--keep", action="store_true")
    p.add_argument("--list", action="store_true")
    a = p.parse_args()
    ROUNDS = a.rounds
    try:
        if a.list or not a.cases:
            print("\n".join(CASES))
            return
        for d in (HOME, TMP, TMP2):
            os.makedirs(d)
        dependency()
        for c in a.cases:
            if c.startswith("spm"):
                for d, who in ((A, "A"), (B, "B")):
                    wipe(d)
                    package(d, who)
            CASES[c]()
    finally:
        if a.keep:
            print("kept: " + BASE, file=sys.stderr)
        else:
            shutil.rmtree(BASE, ignore_errors=True)


if __name__ == "__main__":
    main()
