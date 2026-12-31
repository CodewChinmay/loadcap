#!/usr/bin/env python3
"""What happens when Rust's tools run twice at the same time?

    python3 rust-together.py [--rounds 10] [--jobs 1] [--keep] CASE [CASE ...]
    python3 rust-together.py --list

Makes a new temporary folder with a small project (two copies, A and B, whose
programs print A and B), a CARGO_HOME, a cache and an install folder of its own,
runs each case there and prints one JSON line per case. Deletes only that folder.
Needs cargo on PATH; the nextest, sccache and rust-analyzer cases need those.
The first build downloads a few crates from crates.io, unless --small is given.
Tried on macOS only. The published numbers were made with
  --small --jobs 1 --rounds 5 CASE            (twice; cases about right and wrong)
  --small --jobs 1 --hold 2 --rounds 5 CASE   (twice; cases about waiting)
"""
import argparse, collections, json, os, re, shutil, statistics, subprocess, sys, tempfile, threading, time
import xml.dom.minidom

BASE = os.path.realpath(tempfile.mkdtemp(prefix="rust-together-"))
MARK = os.path.join(BASE, ".made-by-rust-together")
open(MARK, "w").close()
A, B = os.path.join(BASE, "a"), os.path.join(BASE, "b")
NAME = "twice"
PORT = 8752
ENV = {}
SMALL = False
HOLD = 0.0
ROUNDS = 10


def wipe(path):
    """Delete a folder, but only below the temporary folder this script made."""
    path = os.path.realpath(path)
    if not (os.path.exists(MARK) and BASE and path.startswith(BASE + os.sep)):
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


def project(folder, who):
    write(folder + "/Cargo.toml", f"""[package]
name = "{NAME}"
version = "0.1.0"
edition = "2021"

[features]
loud = []

[dependencies]
""" + ("" if SMALL else """serde = { version = "1", features = ["derive"] }
serde_json = "1"
""") + """
[workspace]
""")
    if SMALL:
        hello = f"""pub fn hello() -> String {{
    format!("{{{{\\"who\\":\\"{who}\\",\\"loud\\":{{}}}}}}", cfg!(feature = "loud"))
}}"""
    else:
        hello = f"""use serde::Serialize;

#[derive(Serialize)]
pub struct Hello {{ pub who: &'static str, pub loud: bool }}

pub fn hello() -> String {{
    serde_json::to_string(&Hello {{ who: "{who}", loud: cfg!(feature = "loud") }}).unwrap()
}}"""
    write(folder + "/src/lib.rs", hello + f"""
pub fn root() -> &'static str {{ env!("CARGO_MANIFEST_DIR") }}

#[test]
fn knows_its_name() {{ assert!(hello().contains("\\"{who}\\"")); }}
""")
    write(folder + "/src/main.rs", f"""fn main() {{
    if std::env::args().any(|a| a == "--root") {{ println!("{{}}", {NAME}::root()); return; }}
    println!("{{}}", {NAME}::hello());
}}
""")
    # a slower test file first, as in most projects, then one that starts the program
    write(folder + "/tests/a_slow.rs", """#[test]
fn slow() {
    if let Ok(port) = std::env::var("TWICE_PORT") {
        let _l = std::net::TcpListener::bind(("127.0.0.1", port.parse::<u16>().unwrap())).unwrap();
        std::thread::sleep(std::time::Duration::from_millis(1500));
        return;
    }
    std::thread::sleep(std::time::Duration::from_millis(1500));
}
""")
    write(folder + "/tests/cli.rs", f"""#[test]
fn program_prints_its_name() {{
    let out = std::process::Command::new(env!("CARGO_BIN_EXE_{NAME}")).output().unwrap();
    let out = String::from_utf8(out.stdout).unwrap();
    assert_eq!(out.trim(), "{{\\"who\\":\\"{who}\\",\\"loud\\":false}}");
}}
""")
    write(folder + "/.config/nextest.toml", '[profile.default.junit]\npath = "junit.xml"\n[profile.second.junit]\npath = "junit.xml"\n')
    if HOLD:  # a build script that takes its time, so that a build is long without using the processor
        write(folder + "/build.rs", 'fn main() { println!("cargo:rerun-if-changed=build.rs"); '
              'std::thread::sleep(std::time::Duration::from_millis(%d)); }\n' % (HOLD * 1000))
    write(folder + "/.gitignore", "target\n")
    os.makedirs(folder + "/.git", exist_ok=True)  # what sccache looks for


class Run:
    def __init__(self, args, cwd, env=None, delay=0.0):
        self.args, self.cwd, self.delay = args, cwd, delay
        self.env = dict(ENV, **(env or {}))
        self.lines, self.code, self.secs = [], None, None

    def start(self):
        def work():
            time.sleep(self.delay)
            t0 = time.monotonic()
            p = subprocess.Popen(self.args, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            for line in p.stdout:
                self.lines.append((time.monotonic() - t0, line.rstrip()))
            self.code = p.wait()
            self.secs = time.monotonic() - t0
        self.thread = threading.Thread(target=work)
        self.thread.start()
        return self

    def join(self):
        self.thread.join()
        return self

    @property
    def out(self):
        return "\n".join(l for _, l in self.lines)

    def waited(self):
        """Seconds between 'Blocking waiting' and the next line."""
        total = 0.0
        for i, (t, line) in enumerate(self.lines):
            if "Blocking" in line:
                total += (self.lines[i + 1][0] if i + 1 < len(self.lines) else self.secs) - t
        return total


def together(*runs):
    t0 = time.monotonic()
    for r in runs:
        r.start()
    for r in runs:
        r.join()
    return time.monotonic() - t0


def alone(args, cwd, env=None, check=True):
    r = Run(args, cwd, env)
    together(r)
    if check and r.code != 0:
        raise SystemExit(f"alone it fails already: {args}\n{r.out}")
    return r


def touch(folder, name="src/lib.rs"):
    os.utime(os.path.join(folder, name))


def med(xs):
    return round(statistics.median(xs), 2) if xs else None


class Tally:
    def __init__(self, case):
        self.d = collections.OrderedDict(case=case, rounds=0)
        self.msgs = collections.Counter()
        self.nums = collections.defaultdict(list)
        self.counts = collections.Counter()
        self.sample = None

    def look(self, *runs):
        for r in runs:
            self.counts["exit_nonzero"] += r.code != 0
            for _, l in r.lines:
                if re.search(r"Blocking|^error|panicked at|sccache:|warning: .*lock", l):
                    self.msgs[re.sub(r"\(\d+\)", "(PID)", l.strip().replace(BASE, "<tmp>"))[:300]] += 1
            if r.code != 0 and not self.sample:
                self.sample = r.out.replace(BASE, "<tmp>")[-1800:]

    def done(self, rounds):
        self.d["rounds"] = rounds
        self.d.update(self.counts)
        for k, v in self.nums.items():
            self.d[k + "_median"] = med(v)
            self.d[k + "_max"] = round(max(v), 2)
        self.d["messages"] = self.msgs.most_common(8)
        if self.sample:
            self.d["sample"] = self.sample
        print(json.dumps(self.d, ensure_ascii=False), flush=True)


CASES = collections.OrderedDict()


def case(f):
    CASES[f.__name__.replace("_", "-")] = f
    return f


def prints(path, who, loud=False):
    try:
        out = subprocess.run([path], capture_output=True, text=True, timeout=20).stdout.strip()
    except OSError as e:
        return False
    return out == '{"who":"%s","loud":%s}' % (who, str(loud).lower())


# ---------------------------------------------------------------- cargo
@case
def cargo_two_folders(t):
    """cargo build from nothing in two folders, one after the other and at once"""
    for _ in range(ROUNDS):
        wipe(A + "/target"); wipe(B + "/target")
        a, b = alone(["cargo", "build"], A), alone(["cargo", "build"], B)
        t.nums["one_after_the_other"].append(a.secs + b.secs)
        wipe(A + "/target"); wipe(B + "/target")
        a, b = Run(["cargo", "build"], A), Run(["cargo", "build"], B)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_program"] += (not prints(A + "/target/debug/" + NAME, "A")) + (not prints(B + "/target/debug/" + NAME, "B"))


@case
def cargo_first_download(t):
    """cargo fetch in two folders with an empty CARGO_HOME (needs the network)"""
    home, two = BASE + "/fresh-cargo-home", (BASE + "/d1", BASE + "/d2")
    for f in two:
        write(f + "/Cargo.toml", '[package]\nname = "x"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\n'
              'serde = { version = "1", features = ["derive"] }\nserde_json = "1"\nregex = "1"\n')
        write(f + "/src/lib.rs", "")
    for _ in range(ROUNDS):
        wipe(home); os.makedirs(home)
        e = {"CARGO_HOME": home, "CARGO_NET_OFFLINE": "false"}
        t.nums["alone"].append(alone(["cargo", "fetch"], two[0], e).secs)
        wipe(home); os.makedirs(home)
        a, b = Run(["cargo", "fetch"], two[0], e), Run(["cargo", "fetch"], two[1], e)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.nums["waited"].append(max(a.waited(), b.waited()))
        t.counts["next_run_broken"] += alone(["cargo", "fetch", "--offline"], two[0], e, check=False).code != 0


def shared(t, env, cmd):
    for _ in range(ROUNDS):
        touch(A); touch(B)
        a, b = Run(cmd, A, env), Run(cmd, B, env)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.nums["waited"].append(max(a.waited(), b.waited()))
        if cmd[1] == "run":
            t.counts["exit_0_but_other_folders_program"] += (a.code == 0 and '"A"' not in a.out) + (b.code == 0 and '"B"' not in b.out)


@case
def cargo_shared_target_test(t):
    """cargo test in two folders with one CARGO_TARGET_DIR"""
    shared(t, {"CARGO_TARGET_DIR": BASE + "/shared-target"}, ["cargo", "test"])


@case
def cargo_shared_target_run(t):
    """cargo run in two folders with one CARGO_TARGET_DIR"""
    shared(t, {"CARGO_TARGET_DIR": BASE + "/shared-target"}, ["cargo", "run"])


def broken_b(t, env, cmd, at_once=True):
    """B's unit test is broken, A's is fine: does B's run say so?"""
    old = open(B + "/src/lib.rs").read()
    write(B + "/src/lib.rs", old.replace('contains("\\"B', 'contains("\\"not B'))
    assert open(B + "/src/lib.rs").read() != old
    try:
        for _ in range(ROUNDS):
            for d in set(env.values()):
                wipe(d.split("/{")[0])
            touch(A); touch(B)
            a, b = Run(cmd, A, env), Run(cmd, B, env, 0.2)
            if at_once:
                together(a, b)
            else:
                together(a); together(b)
            t.look(a, b)
            t.counts["broken_B_passed"] += b.code == 0
            t.counts["good_A_failed"] += a.code != 0
            t.counts["B_ran_test_of_B"] += "src/lib.rs" in b.out and "not B" in b.out
    finally:
        write(B + "/src/lib.rs", old)


@case
def cargo_shared_target_broken_b(t):
    """one CARGO_TARGET_DIR, at once: B's failing test"""
    broken_b(t, {"CARGO_TARGET_DIR": BASE + "/shared-target"}, ["cargo", "test"])


@case
def cargo_shared_target_broken_b_apart(t):
    """one CARGO_TARGET_DIR, first A, then B: B's failing test"""
    broken_b(t, {"CARGO_TARGET_DIR": BASE + "/shared-target"}, ["cargo", "test"], at_once=False)


@case
def cargo_shared_build_dir_broken_b(t):
    broken_b(t, {"CARGO_BUILD_BUILD_DIR": BASE + "/shared-build"}, ["cargo", "test"])


@case
def cargo_shared_build_dir_by_path_broken_b(t):
    """one place for all build folders, but one folder per workspace path"""
    broken_b(t, {"CARGO_BUILD_BUILD_DIR": BASE + "/shared-build/{workspace-path-hash}"}, ["cargo", "test"])


@case
def cargo_own_targets_broken_b(t):
    broken_b(t, {}, ["cargo", "test"])


@case
def nextest_shared_target_broken_b(t):
    broken_b(t, {"CARGO_TARGET_DIR": BASE + "/shared-target"}, ["cargo", "nextest", "run"])


@case
def cargo_shared_build_dir_test(t):
    """cargo test in two folders, own target folders, one CARGO_BUILD_BUILD_DIR"""
    shared(t, {"CARGO_BUILD_BUILD_DIR": BASE + "/shared-build"}, ["cargo", "test"])


@case
def cargo_shared_build_dir_run(t):
    shared(t, {"CARGO_BUILD_BUILD_DIR": BASE + "/shared-build"}, ["cargo", "run"])


@case
def cargo_shared_build_dir_saves(t):
    """second folder's first build when the first folder has built: own build dir and shared"""
    for _ in range(ROUNDS):
        wipe(A + "/target"); wipe(B + "/target"); wipe(BASE + "/shared-build2")
        alone(["cargo", "build"], A)
        t.nums["own"].append(alone(["cargo", "build"], B).secs)
        wipe(A + "/target"); wipe(B + "/target")
        e = {"CARGO_BUILD_BUILD_DIR": BASE + "/shared-build2"}
        alone(["cargo", "build"], A, e)
        r = alone(["cargo", "build"], B, e)
        t.nums["shared"].append(r.secs)
        t.look(r)


def same(t, one, two, env2=None, cold=True, delay=0.0, folder=A):
    for _ in range(ROUNDS):
        if cold:
            wipe(folder + "/target")
        else:
            alone(one + (["--no-run"] if one[1] == "test" else []), folder)
        a, b = Run(one, folder), Run(two, folder, env2, delay)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.nums["first"].append(a.secs); t.nums["second"].append(b.secs)
        t.nums["waited"].append(max(a.waited(), b.waited()))
        t.counts["rounds_with_blocking_line"] += "Blocking" in a.out + b.out
        after = alone(["cargo", "build"], folder, check=False)
        t.counts["next_run_broken"] += after.code != 0 or not prints(folder + "/target/debug/" + NAME, "A")


@case
def cargo_same_folder_build_build(t):
    same(t, ["cargo", "build"], ["cargo", "build"])


@case
def cargo_same_folder_test_test(t):
    same(t, ["cargo", "test"], ["cargo", "test"])


@case
def cargo_same_folder_build_test(t):
    same(t, ["cargo", "build"], ["cargo", "test"])


@case
def cargo_same_folder_build_clippy(t):
    same(t, ["cargo", "build"], ["cargo", "clippy"])


@case
def cargo_same_folder_build_release(t):
    same(t, ["cargo", "build"], ["cargo", "build", "--release"])


@case
def cargo_same_folder_test_beside_features(t):
    """cargo test while cargo build --features loud runs in the same folder"""
    same(t, ["cargo", "test"], ["cargo", "build", "--features", "loud"], cold=False, delay=0.3)


@case
def cargo_same_folder_test_beside_features_own_target(t):
    """the same, the second with a target folder of its own"""
    same(t, ["cargo", "test"], ["cargo", "build", "--features", "loud"], {"CARGO_TARGET_DIR": A + "/target/second"}, cold=False, delay=0.3)


@case
def cargo_same_folder_clean_beside_build(t):
    same(t, ["cargo", "build"], ["cargo", "clean"], delay=1.0)


@case
def cargo_same_folder_clean_beside_test(t):
    """cargo clean while the tests run (compiling is over)"""
    same(t, ["cargo", "test"], ["cargo", "clean"], cold=False, delay=0.5)


@case
def cargo_test_fixed_port(t):
    """a test that opens a fixed port, two folders"""
    e = {"TWICE_PORT": str(PORT)}
    for f in (A, B):
        alone(["cargo", "test", "--no-run"], f)
    for _ in range(ROUNDS):
        a, b = Run(["cargo", "test"], A, e), Run(["cargo", "test"], B, e)
        together(a, b)
        t.look(a, b)


# ---------------------------------------------------------------- cargo install
def installs(t, one, two, names, cwd2=A, fresh=True):
    root = BASE + "/installed"
    for _ in range(ROUNDS):
        if fresh:
            wipe(root)
        a = Run(["cargo", "install", "--debug", "--root", root] + one, A)
        b = Run(["cargo", "install", "--debug", "--root", root] + two, cwd2)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.nums["waited"].append(max(a.waited(), b.waited()))
        t.counts["program_missing"] += sum(not os.path.exists(f"{root}/bin/{n}") for n in names)
        listed = alone(["cargo", "install", "--list", "--root", root], A).out
        t.counts["missing_in_list"] += sum(n not in listed for n in names)


@case
def install_same_tool(t):
    installs(t, ["cargo-hack"], ["cargo-hack"], ["cargo-hack"])


@case
def install_two_tools(t):
    installs(t, ["cargo-hack"], ["cargo-minimal-versions"], ["cargo-hack", "cargo-minimal-versions"])


@case
def install_path_from_two_folders(t):
    """cargo install --path . in two worktrees of one project"""
    root = BASE + "/installed-path"
    for _ in range(ROUNDS):
        wipe(root)
        cmd = ["cargo", "install", "--debug", "--path", ".", "--root", root]
        a, b = Run(cmd, A), Run(cmd, B)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["left_program_is_A"] += prints(root + "/bin/" + NAME, "A")
        t.counts["left_program_is_B"] += prints(root + "/bin/" + NAME, "B")
        t.counts["both_exit_0"] += a.code == 0 and b.code == 0


# ---------------------------------------------------------------- nextest
NX = ["cargo", "nextest", "run"]


@case
def nextest_two_folders(t):
    for f in (A, B):
        alone(NX, f)
    for _ in range(ROUNDS):
        t.nums["one_after_the_other"].append(alone(NX, A).secs + alone(NX, B).secs)
        a, b = Run(NX, A), Run(NX, B)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)


@case
def nextest_shared_target(t):
    shared(t, {"CARGO_TARGET_DIR": BASE + "/shared-target"}, NX)


@case
def nextest_same_folder(t):
    same(t, NX, NX)


@case
def nextest_beside_cargo_test(t):
    same(t, NX, ["cargo", "test"])


@case
def nextest_same_folder_beside_features(t):
    same(t, NX, ["cargo", "build", "--features", "loud"], cold=False, delay=0.3)


@case
def nextest_one_thread_beside_features(t):
    """the same with one test at a time, so that the program starts late in the run"""
    same(t, NX + ["--test-threads", "1"], ["cargo", "build", "--features", "loud"], cold=False, delay=0.3)


def junit(t, more, env, second):
    """two filters at once: how often does each run find its own test in its report?"""
    one, two = NX + ["-E", "test(slow)"], NX + more + ["-E", "test(program_prints)"]
    alone(one, A); alone(two, A, env)
    first = A + "/target/nextest/default/junit.xml"
    for _ in range(ROUNDS):
        for path in {first, second}:
            if os.path.exists(path):
                os.unlink(path)
        a, b = Run(one, A), Run(two, A, env)
        together(a, b)
        t.look(a, b)
        t.counts["first_found_its_report"] += os.path.exists(first) and "slow" in open(first).read()
        t.counts["second_found_its_report"] += os.path.exists(second) and "program_prints" in open(second).read()


@case
def nextest_junit_own_target(t):
    """the second run with a CARGO_TARGET_DIR of its own: the report still goes to <workspace>/target/nextest"""
    junit(t, [], {"CARGO_TARGET_DIR": A + "/target/second"}, A + "/target/nextest/default/junit.xml")
    t.counts["file_below_second_target"] += os.path.exists(A + "/target/second/nextest/default/junit.xml")


@case
def nextest_junit_own_profile(t):
    """the second run with --profile second"""
    junit(t, ["--profile", "second"], {}, A + "/target/nextest/second/junit.xml")


@case
def nextest_same_folder_junit(t):
    """two runs with different filters in one folder: whose junit.xml is left?"""
    alone(NX, A)
    path = A + "/target/nextest/default/junit.xml"
    for _ in range(ROUNDS):
        if os.path.exists(path):
            os.unlink(path)
        a, b = Run(NX + ["-E", "test(slow)"], A), Run(NX + ["-E", "test(program_prints)"], A)
        together(a, b)
        t.look(a, b)
        try:
            text = open(path).read()
            xml.dom.minidom.parseString(text)
            t.counts["report_has_first"] += "slow" in text
            t.counts["report_has_second"] += "program_prints" in text
        except Exception:
            t.counts["report_missing_or_broken"] += 1


# ---------------------------------------------------------------- sccache
def sc_env(n, **more):
    e = {"RUSTC_WRAPPER": "sccache", "SCCACHE_DIR": f"{BASE}/sccache-{n}", "SCCACHE_SERVER_PORT": str(PORT + 1),
         "SCCACHE_ERROR_LOG": f"{BASE}/sccache-{n}.log"}
    e.update(more)
    return e


def sc_stop(e):
    subprocess.run(["sccache", "--stop-server"], env=dict(ENV, **e), capture_output=True)


def sc_stats(e):
    r = subprocess.run(["sccache", "--show-stats", "--stats-format", "json"], env=dict(ENV, **e), capture_output=True, text=True)
    s = json.loads(r.stdout)["stats"]
    return sum(s["cache_hits"]["counts"].values()), sum(s["cache_misses"]["counts"].values())


@case
def sccache_two_folders_no_server_yet(t):
    """two builds at once, empty cache, no server running: do both find one server?"""
    for i in range(ROUNDS):
        e = sc_env("cold")
        wipe(BASE + "/sccache-cold"); wipe(A + "/target"); wipe(B + "/target")
        a, b = Run(["cargo", "build"], A, e), Run(["cargo", "build"], B, e)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_program"] += (not prints(A + "/target/debug/" + NAME, "A")) + (not prints(B + "/target/debug/" + NAME, "B"))
        h, m = sc_stats(e)
        t.nums["hits"].append(h); t.nums["misses"].append(m)
        sc_stop(e)


def sc_second(t, **more):
    e = sc_env("second", **more)
    for _ in range(ROUNDS):
        wipe(BASE + "/sccache-second"); wipe(A + "/target"); wipe(B + "/target")
        t.nums["first_folder"].append(alone(["cargo", "build"], A, e).secs)
        h0, m0 = sc_stats(e)
        r = alone(["cargo", "build"], B, e)
        t.nums["second_folder"].append(r.secs)
        h1, m1 = sc_stats(e)
        t.nums["second_hits"].append(h1 - h0); t.nums["second_misses"].append(m1 - m0)
        root = subprocess.run([B + "/target/debug/" + NAME, "--root"], capture_output=True, text=True).stdout.strip()
        t.counts["program_of_B_names_folder_A"] += root == A
        t.look(r)
        sc_stop(e)


@case
def sccache_second_folder(t):
    sc_second(t)


@case
def sccache_second_folder_git_root(t):
    sc_second(t, SCCACHE_BASEDIRS_GIT_ROOT="true")


@case
def sccache_second_folder_git_root_no_incremental(t):
    """two identical checkouts, CARGO_INCREMENTAL=0: env!("CARGO_MANIFEST_DIR") of the other one"""
    old = open(B + "/src/lib.rs").read()
    write(B + "/src/lib.rs", open(A + "/src/lib.rs").read())
    try:
        sc_second(t, SCCACHE_BASEDIRS_GIT_ROOT="true", CARGO_INCREMENTAL="0")
    finally:
        write(B + "/src/lib.rs", old)


@case
def sccache_second_folder_git_root_verbatim(t):
    old = open(B + "/src/lib.rs").read()
    write(B + "/src/lib.rs", open(A + "/src/lib.rs").read())
    try:
        sc_second(t, SCCACHE_BASEDIRS_GIT_ROOT="true", CARGO_INCREMENTAL="0",
                  SCCACHE_BASEDIRS_VERBATIM_ENV_DEPS="CARGO_MANIFEST_DIR,CARGO_MANIFEST_PATH")
    finally:
        write(B + "/src/lib.rs", old)


@case
def sccache_two_servers_one_cache(t):
    """each folder its own port, one SCCACHE_DIR"""
    e1 = sc_env("two"); e2 = dict(e1, SCCACHE_SERVER_PORT=str(PORT + 2))
    for _ in range(ROUNDS):
        wipe(BASE + "/sccache-two"); wipe(A + "/target"); wipe(B + "/target")
        a, b = Run(["cargo", "build"], A, e1), Run(["cargo", "build"], B, e2)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_program"] += (not prints(A + "/target/debug/" + NAME, "A")) + (not prints(B + "/target/debug/" + NAME, "B"))
        sc_stop(e1); sc_stop(e2)
        wipe(A + "/target")
        t.counts["next_run_broken"] += alone(["cargo", "build"], A, e1, check=False).code != 0
        sc_stop(e1)


def tiny(n, who, env):
    """n tiny crates compiled through sccache at the same moment"""
    out = f"{BASE}/tiny-{who}"
    os.makedirs(out, exist_ok=True)
    runs = []
    for i in range(n):
        write(f"{out}/c{i}.rs", f"pub fn f() -> u32 {{ {i} }}\n")
        runs.append(Run(["sccache", "rustc", "--crate-name", f"c{i}", "--crate-type", "lib", "--emit=dep-info,metadata,link",
                         "--out-dir", out, "-C", "extra-filename=-x", f"c{i}.rs"], out, env))
    return runs


@case
def sccache_eight_clients_no_server(t):
    """eight compiles at the same moment, no server running"""
    for _ in range(ROUNDS):
        e = sc_env("tiny"); wipe(BASE + "/sccache-tiny")
        runs = tiny(8, "a", e)
        together(*runs)
        t.look(*runs)
        t.nums["counted_by_server"].append(sum(sc_stats(e)))
        sc_stop(e)


def sc_tiny_stop(t, **more):
    for i in range(ROUNDS):
        e = sc_env("tiny", **more); wipe(BASE + "/sccache-tiny")
        alone(["sccache", "--start-server"], BASE, e, check=False)
        runs = tiny(8, "a", e)
        stop = Run(["sccache", "--stop-server"], BASE, sc_env("tiny"), delay=0.02 * (i % 5))
        together(stop, *runs)
        t.look(*runs)
        t.counts["rounds_with_failed_compile"] += any(r.code for r in runs)
        sc_stop(e)


@case
def sccache_stop_beside_compiles(t):
    sc_tiny_stop(t)


@case
def sccache_stop_beside_compiles_ignore(t):
    sc_tiny_stop(t, SCCACHE_IGNORE_SERVER_IO_ERROR="1")


@case
def sccache_two_servers_same_crates(t):
    """two servers (two ports), one SCCACHE_DIR, the same crates at the same moment"""
    e1 = sc_env("tiny"); e2 = dict(e1, SCCACHE_SERVER_PORT=str(PORT + 2))
    for _ in range(ROUNDS):
        wipe(BASE + "/sccache-tiny")
        runs = tiny(4, "a", e1) + tiny(4, "b", e2)
        together(*runs)
        t.look(*runs)
        sc_stop(e1); sc_stop(e2)
        again = tiny(4, "a", e1)
        together(*again)
        t.counts["next_run_broken"] += any(x.code for x in again)
        sc_stop(e1)


@case
def sccache_second_folder_no_incremental(t):
    sc_second(t, CARGO_INCREMENTAL="0")


def sc_stopped(t, **more):
    for _ in range(ROUNDS):
        e = sc_env("stop", **more)
        wipe(BASE + "/sccache-stop"); wipe(A + "/target")
        a = Run(["cargo", "build"], A, e)
        b = Run(["sccache", "--stop-server"], B, sc_env("stop"), delay=2.0)
        together(a, b)
        t.look(a)
        sc_stop(e)
        t.counts["next_run_broken"] += alone(["cargo", "build"], A, e, check=False).code != 0
        sc_stop(e)


@case
def sccache_stop_beside_build(t):
    sc_stopped(t)


@case
def sccache_stop_beside_build_ignore(t):
    sc_stopped(t, SCCACHE_IGNORE_SERVER_IO_ERROR="1")


@case
def sccache_stop_beside_build_own_port(t):
    sc_stopped(t, SCCACHE_SERVER_PORT=str(PORT + 2))


# ---------------------------------------------------------------- rust-analyzer
class Analyzer:
    """Just enough of an editor: open a folder, save a file, wait for the check."""

    def __init__(self, folder, options):
        self.folder, self.n = folder, 0
        self.p = subprocess.Popen(["rust-analyzer"], cwd=folder, env=ENV, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.lock, self.cond = threading.Lock(), threading.Condition()
        self.ended, self.quiet, self.log = 0, False, []
        threading.Thread(target=self.read, daemon=True).start()
        uri = "file://" + folder
        self.request("initialize", {"processId": os.getpid(), "rootUri": uri,
            "workspaceFolders": [{"uri": uri, "name": "x"}], "initializationOptions": options,
            "capabilities": {"window": {"workDoneProgress": True}, "workspace": {"workspaceFolders": True},
                             "experimental": {"serverStatusNotification": True}}})
        time.sleep(1)
        self.send({"method": "initialized", "params": {}})
        self.doc = uri + "/src/lib.rs"
        self.send({"method": "textDocument/didOpen", "params": {"textDocument": {
            "uri": self.doc, "languageId": "rust", "version": 1, "text": open(folder + "/src/lib.rs").read()}}})

    def send(self, m):
        m["jsonrpc"] = "2.0"
        body = json.dumps(m).encode()
        with self.lock:
            self.p.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
            self.p.stdin.flush()

    def request(self, method, params):
        self.n += 1
        self.send({"id": self.n, "method": method, "params": params})

    def read(self):
        while True:
            size = 0
            while True:
                h = self.p.stdout.readline()
                if not h:
                    return
                if h.lower().startswith(b"content-length"):
                    size = int(h.split(b":")[1])
                if h == b"\r\n":
                    break
            m = json.loads(self.p.stdout.read(size))
            if "method" in m and "id" in m:
                items = m.get("params", {}).get("items") if isinstance(m.get("params"), dict) else None
                self.send({"id": m["id"], "result": [None] * len(items) if items else None})
            with self.cond:
                if m.get("method") == "$/progress":
                    v, tok = m["params"]["value"], str(m["params"]["token"])
                    self.log.append((time.monotonic(), tok, v.get("kind"), v.get("title") or v.get("message")))
                    if ("flycheck" in tok or "cargo check" in tok) and v.get("kind") == "end":
                        self.ended += 1
                if m.get("method") == "experimental/serverStatus":
                    self.quiet = m["params"].get("quiescent", False)
                self.cond.notify_all()

    def wait(self, test, secs=120):
        with self.cond:
            if not self.cond.wait_for(test, secs):
                raise SystemExit("rust-analyzer: nothing for %d s; last: %r" % (secs, self.log[-5:]))

    def save(self):
        """Save the file; returns the seconds until the check is over."""
        before, t0 = self.ended, time.monotonic()
        self.send({"method": "textDocument/didSave", "params": {"textDocument": {"uri": self.doc}}})
        self.wait(lambda: self.ended > before)
        return time.monotonic() - t0

    def close(self):
        self.request("shutdown", None)
        time.sleep(0.3)
        self.send({"method": "exit", "params": None})
        threading.Timer(15, lambda: self.p.returncode is None and self.p.terminate()).start()
        _, status, usage = os.wait4(self.p.pid, 0)
        self.p.returncode = os.waitstatus_to_exitcode(status)
        return usage.ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)


def analyzer(t, options, target):
    ra = Analyzer(A, options)
    ra.wait(lambda: ra.quiet and ra.ended > 0)
    try:
        for _ in range(ROUNDS):
            wipe(A + "/target")
            t.nums["check_alone"].append(ra.save())
            wipe(A + "/target")
            t.nums["build_alone"].append(alone(["cargo", "build"], A).secs)
            wipe(A + "/target")
            box = []
            th = threading.Thread(target=lambda: box.append(ra.save()))
            th.start()
            r = Run(["cargo", "build"], A, delay=0.5)
            together(r); th.join()
            t.look(r)
            t.nums["check_beside_build"].append(box[0]); t.nums["build_beside_check"].append(r.secs)
            t.nums["build_waited"].append(r.waited())
            t.counts["rounds_with_blocking_line"] += "Blocking" in r.out
    finally:
        t.nums["peak_memory_mb"].append(ra.close())


@case
def analyzer_beside_build(t):
    analyzer(t, {}, None)


@case
def analyzer_beside_build_own_target(t):
    analyzer(t, {"cargo": {"targetDir": True}}, None)


@case
def analyzer_two_folders(t):
    x, y = Analyzer(A, {}), Analyzer(B, {})
    try:
        for r in (x, y):
            r.wait(lambda: r.quiet and r.ended > 0)
        for _ in range(ROUNDS):
            wipe(A + "/target"); wipe(B + "/target")
            t.nums["one_after_the_other"].append(x.save() + y.save())
            wipe(A + "/target"); wipe(B + "/target")
            t0 = time.monotonic()
            th = threading.Thread(target=x.save); th.start(); y.save(); th.join()
            t.nums["at_once"].append(time.monotonic() - t0)
    finally:
        t.nums["peak_memory_mb_first"].append(x.close()); t.nums["peak_memory_mb_second"].append(y.close())


def main():
    global ROUNDS, SMALL, HOLD
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("cases", nargs="*"); p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--jobs", type=int, default=0, help="CARGO_BUILD_JOBS for each cargo")
    p.add_argument("--small", action="store_true", help="no dependencies: seconds instead of minutes, for the cases about right and wrong")
    p.add_argument("--hold", type=float, default=0, metavar="SECONDS", help="a build script that sleeps so long: builds that last without using the processor")
    p.add_argument("--list", action="store_true"); p.add_argument("--keep", action="store_true")
    o = p.parse_args()
    if o.list or not o.cases:
        print("\n".join(CASES)); return
    ROUNDS, SMALL, HOLD = o.rounds, o.small, o.hold
    ENV.update(os.environ)
    for k in list(ENV):
        if k.startswith(("CARGO_", "SCCACHE_", "RUSTC", "RUSTFLAGS")) and k != "CARGO_HOME":
            del ENV[k]
    ENV.update(CARGO_HOME=BASE + "/cargo-home", CARGO_TERM_COLOR="never", CARGO_NET_OFFLINE="false")
    if o.jobs:
        ENV["CARGO_BUILD_JOBS"] = str(o.jobs)
    os.makedirs(ENV["CARGO_HOME"])
    project(A, "A"); project(B, "B")
    alone(["cargo", "build"], A)
    shutil.copy(A + "/Cargo.lock", B + "/Cargo.lock")
    alone(["cargo", "build"], B)
    for name in o.cases:
        t = Tally(name)
        CASES[name](t)
        t.done(ROUNDS)


if __name__ == "__main__":
    try:
        main()
    finally:
        if "--keep" in sys.argv:
            print("kept: " + BASE, file=sys.stderr)
        else:
            wipe(os.path.join(BASE, "cargo-home"))
            if os.path.exists(MARK):
                shutil.rmtree(BASE, ignore_errors=True)
