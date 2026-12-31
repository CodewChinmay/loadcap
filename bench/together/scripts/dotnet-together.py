#!/usr/bin/env python3
"""What happens when dotnet build, test, restore, pack, run or tool install run twice at the same time?

    DOTNET_ROOT=/folder/of/an/sdk python3 dotnet-together.py [--rounds 10] [--keep] CASE [CASE ...]
    python3 dotnet-together.py --list

Makes a new temporary folder with a small solution (two copies, A and B, whose
programs say A and B), a home folder and a package folder of its own, runs each case
there and prints one JSON line per case. Deletes only that folder.
Use an SDK of its own (dotnet-install.sh --install-dir), because the build servers
are shared by everything that uses the same SDK: the script stops them at the end, and
it refuses to start while programs of that SDK are running. The first restore
downloads packages. macOS and Linux.
"""
import argparse, collections, json, os, re, shutil, signal, statistics, subprocess, sys, tempfile, threading, time, urllib.request

BASE = os.path.realpath(tempfile.mkdtemp(prefix="nt-", dir=os.environ.get("DOTNET_TOGETHER_DIR")))
MARK = os.path.join(BASE, ".made-by-dotnet-together")
open(MARK, "w").close()
HOME = BASE + "/home"
os.makedirs(HOME)
SDK = os.path.realpath(os.environ.get("DOTNET_ROOT") or "/nonexistent")
DOTNET = SDK + "/dotnet"
PORT = 8810
CLASSES, ROUNDS, TESTS = 150, 10, 13
LIMIT = 240  # seconds until a run counts as hanging

ENV = {k: v for k, v in os.environ.items() if not re.match(r"DOTNET_|MSBUILD|NUGET_|ASPNETCORE_|VSTEST|XDG_|JAVA_", k, re.I)}
ENV.update(HOME=HOME, DOTNET_ROOT=SDK, DOTNET_CLI_HOME=HOME, NUGET_PACKAGES=HOME + "/.nuget/packages", PATH=SDK + os.pathsep + ENV["PATH"],
           DOTNET_NOLOGO="1", DOTNET_CLI_TELEMETRY_OPTOUT="1", DOTNET_GENERATE_ASPNET_CERTIFICATE="false",
           DOTNET_ADD_GLOBAL_TOOLS_TO_PATH="false", DOTNET_CLI_UI_LANGUAGE="en", MSBUILDTERMINALLOGGER="off", LC_ALL="en_US.UTF-8")
if os.environ.get("DOTNET_PROCESSOR_COUNT"):  # to be kind to a busy computer
    ENV["DOTNET_PROCESSOR_COUNT"] = os.environ["DOTNET_PROCESSOR_COUNT"]
A, B = BASE + "/a", BASE + "/b"
M = ["-m:2"]


def wipe(path):
    """Delete a folder, but only below the temporary folder this script made."""
    path = os.path.realpath(path)
    if not (os.path.exists(MARK) and path.startswith(BASE + os.sep)):
        raise SystemExit("refusing to delete " + path)
    for _ in range(5):
        if not os.path.exists(path):
            return
        shutil.rmtree(path, ignore_errors=True)
        time.sleep(0.2)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def who_is(folder, who):
    write(folder + "/Lib/Who.cs", 'namespace Lib;\npublic static class Who { public static string Name => "%s"; }\n' % who)


def project(folder, who):
    if os.path.exists(folder):
        return
    head = '<Project Sdk="Microsoft.NET.Sdk">\n  <PropertyGroup><TargetFramework>net11.0</TargetFramework><ImplicitUsings>enable</ImplicitUsings><Nullable>enable</Nullable>%s</PropertyGroup>\n  <ItemGroup>%s</ItemGroup>\n</Project>\n'
    head = head.replace("net11.0", "net%s.0" % VERSION.split(".")[0])
    libs = ["Lib"] + ["Part%d" % i for i in range(1, 5)]
    for n, l in enumerate(libs):
        ref = '<ProjectReference Include="../Lib/Lib.csproj" />' if n else '<PackageReference Include="Newtonsoft.Json" Version="13.0.3" />'
        write(f"{folder}/{l}/{l}.csproj", head % ("", ref))
        for i in range(CLASSES if n == 0 else 20):
            write(f"{folder}/{l}/C{i}.cs", f"namespace {l};\npublic class C{i} {{\n  public static int N(int x) => x + {i};\n" + "".join(
                f"  public static List<int> L{j}(List<int> a) => a.Select(x => x + {j}).Where(x => x % 3 != 1).OrderBy(x => -x).ToList();\n" for j in range(12)) + "}\n")
    who_is(folder, who)
    refs = "".join(f'<ProjectReference Include="../{l}/{l}.csproj" />' for l in libs)
    write(folder + "/App/App.csproj", head % ("<OutputType>Exe</OutputType>", refs))
    write(folder + "/App/Program.cs", 'Console.WriteLine($"{Lib.Who.Name} {typeof(Lib.Who).Assembly.GetTypes().Count(t => t.IsPublic)} {Part4.C1.N(1)}");\nif (args.Length > 0) Thread.Sleep(int.Parse(args[0]));\n')
    write(folder + "/Tests/Tests.csproj", head % ("<IsPackable>false</IsPackable>", refs + '<PackageReference Include="Microsoft.NET.Test.Sdk" Version="17.14.1" /><PackageReference Include="xunit" Version="2.9.3" /><PackageReference Include="xunit.runner.visualstudio" Version="3.1.5" /><Using Include="Xunit" />'))
    for t in range(6):
        write(f"{folder}/Tests/T{t}.cs", f"""namespace Tests;
public class T{t} {{
  [Fact] public void Slow() {{ Thread.Sleep(800); Assert.Equal({t} + 1, Lib.C{t}.N(1)); }}
  [Fact] public void FromThisFolder() => Assert.Equal(File.ReadAllText(Path.Combine(AppContext.BaseDirectory, "../../../../who.txt")).Trim(), Lib.Who.Name);
}}
""")
    write(folder + "/Tests/Env.cs", """namespace Tests;
public class Env {
  [Fact] public void Port() {
    var p = Environment.GetEnvironmentVariable("TWICE_PORT");
    if (p == null) return;
    var s = new System.Net.Sockets.TcpListener(System.Net.IPAddress.Loopback, int.Parse(p)); s.Start(); Thread.Sleep(1500); s.Stop();
  }
}
""")
    write(folder + "/who.txt", who)
    write(folder + "/Shop.slnx", "<Solution>\n" + "".join(f'  <Project Path="{p}/{p}.csproj" />\n' for p in libs + ["App", "Tests"]) + "</Solution>\n")
    write(folder + "/nuget.config", '<configuration><packageSources><clear /><add key="nuget.org" value="https://api.nuget.org/v3/index.json" /></packageSources></configuration>\n')


class Run:
    def __init__(self, args, cwd, env=None, delay=0.0, group=False):
        self.group = group  # a process group of its own, so that Ctrl+C reaches the program that dotnet run starts
        self.args, self.cwd, self.delay = [DOTNET] + args, cwd, delay
        self.env = dict(ENV, **(env or {}))
        self.lines, self.code, self.secs, self.p, self.hung = [], None, None, None, False

    def start(self):
        def work():
            time.sleep(self.delay)
            t0 = time.monotonic()
            # Output goes to a file: build servers that stay alive would keep a pipe open.
            with tempfile.TemporaryFile("w+", dir=BASE, errors="replace") as f:
                self.p = subprocess.Popen(self.args, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.STDOUT, start_new_session=self.group)
                try:
                    self.code = self.p.wait(LIMIT)
                except subprocess.TimeoutExpired:
                    self.hung = True
                    self.p.kill()
                    self.code = self.p.wait()
                self.secs = time.monotonic() - t0
                f.seek(0)
                self.lines = f.read().splitlines()
        self.thread = threading.Thread(target=work)
        self.thread.start()
        return self

    def join(self):
        self.thread.join()
        return self

    @property
    def out(self):
        return "\n".join(self.lines)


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
        raise SystemExit(f"alone it fails already: {args}\n{r.out[-4000:]}")
    return r


def clean_text(s):
    s = s.replace(BASE, "<tmp>").replace(SDK, "<sdk>")
    return re.sub(r"'?\.?NET Host \(\d+\)[^']*'?", ".NET Host (N)", s)


INTERESTING = re.compile(r"error|warning|lock|because it is being used|already in use|Could not|Unable to|Cannot|xception|corrupt|terminated|retry|not find", re.I)
BORING = re.compile(r"^\d+ (Warning|Error)\(s\)$|Failed: +0")


class Tally:
    def __init__(self, case):
        self.d = collections.OrderedDict(case=case, sdk=VERSION, rounds=0)
        self.msgs, self.counts = collections.Counter(), collections.Counter()
        self.nums, self.samples = collections.defaultdict(list), []

    def look(self, *runs):
        bad = False
        for n, r in enumerate(runs):
            self.counts["exit_nonzero"] += r.code != 0
            self.counts["exit_nonzero_of_" + "first second third".split()[n]] += r.code != 0
            self.counts["hung"] += r.hung
            bad = bad or r.code != 0
            for l in {re.sub(r"\b(C|Part|T)\d+\b", r"\1N", clean_text(x.strip()))[:330] for x in r.lines if INTERESTING.search(x) and not BORING.search(x.strip())}:
                self.msgs[l] += 1
            if r.code != 0 and len(self.samples) < 6:
                s = f"exit {r.code}\n" + clean_text(r.out)[-2500:]
                key = " ".join(sorted(set(re.findall(r"error (\w+)", s)))) or s[:200]
                if key not in [k for k, _ in self.samples]:
                    self.samples.append((key, s))
        self.counts["rounds_with_a_failure"] += bad

    def done(self, rounds):
        self.d["rounds"] = rounds
        self.d.update(self.counts)
        for k, v in self.nums.items():
            self.d[k + "_median"] = round(statistics.median(v), 2)
            self.d[k + "_max"] = round(max(v), 2)
        self.d["messages"] = self.msgs.most_common(14)
        if self.samples:
            self.d["samples"] = [s for _, s in self.samples]
        print(json.dumps(self.d, ensure_ascii=False), flush=True)


CASES = collections.OrderedDict()


def case(f):
    CASES[f.__name__.replace("_", "-")] = f
    return f


def says(folder, config="Debug", out=None):
    dll = out or f"{folder}/App/bin/{config}/net{VERSION.split('.')[0]}.0/App.dll"
    r = subprocess.run([DOTNET, dll], env=ENV, cwd=folder, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else "does not start"


def right(folder, who, **k):
    return says(folder, **k) == f"{who} {CLASSES + 1} 2"


def passed(r):
    m = re.search(r"Passed: +(\d+)", r.out)
    return int(m.group(1)) if m else 0


def wipe_out(folder):
    for p in os.listdir(folder):
        for o in ("bin", "obj"):
            if os.path.isdir(f"{folder}/{p}/{o}"):
                wipe(f"{folder}/{p}/{o}")


def ready(*folders):
    for f in folders or (A, B):
        project(f, "A" if f == A else "B")
        who_is(f, "A" if f == A else "B")
        alone(["build"] + M, f)


def servers():
    """Processes of this SDK that are still there: (pid, MB, kind); None where ps is not allowed (a sandbox)"""
    try:
        ps = subprocess.run(["ps", "-axo", "pid=,rss=,command="], capture_output=True, text=True).stdout
    except OSError:
        return None
    found = []
    for l in ps.splitlines():
        pid, rss, cmd = (l.split(None, 2) + ["", ""])[:3]
        if SDK + "/" in cmd and "dotnet-together" not in cmd:
            m = re.search(r"nodemode:(\d+)", cmd, re.I)
            found.append((int(pid), int(rss) / 1024, "compiler server" if "VBCSCompiler" in cmd else "MSBuild server" if m and m[1] == "8" else "MSBuild node" if m else "other"))
    return found


def shutdown():
    subprocess.run([DOTNET, "build-server", "shutdown"], cwd=BASE, env=ENV, capture_output=True, timeout=120)
    for _ in range(20):
        if servers() is None:
            return time.sleep(2)
        if not servers():
            return
        time.sleep(0.5)


def server_note(t, key):
    s = servers()
    if s is None:
        print(f"{time.strftime('%H:%M:%S')} {t.d['case']} {key}: look now with ps", file=sys.stderr, flush=True)
        return time.sleep(4)
    t.d[key] = dict(collections.Counter(k for _, _, k in s), MB=round(sum(m for _, m, _ in s)))


def two_folders(t, cmd, env=None, tests=False, fresh=True):
    ready()
    shutdown()
    for i in range(ROUNDS):
        for both in (False, True):
            if fresh:
                wipe_out(A); wipe_out(B)
            a, b = Run(cmd, A, env), Run(cmd, B, env)
            if both:
                t.nums["at_once"].append(together(a, b))
                t.look(a, b)
                t.counts["wrong_program"] += (not right(A, "A")) + (not right(B, "B"))
                if tests:
                    t.counts["wrong_test_count"] += (passed(a) != TESTS) + (passed(b) != TESTS)
            else:
                t.nums["one_after_the_other"].append(together(a) + together(b))
                if a.code or b.code:
                    raise SystemExit("alone it fails already\n" + a.out + b.out)
            if i == 0:
                server_note(t, "servers_after_" + ("at_once" if both else "one_after_the_other"))
                if not both:
                    shutdown()


@case
def build_two_folders(t):
    """dotnet build (bin and obj deleted) in two folders, one after the other and at once"""
    two_folders(t, ["build"] + M)


def tiny():
    for w in "ab":
        d = f"{BASE}/tiny-{w}"
        write(d + "/Tiny.csproj", '<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><TargetFramework>net%s.0</TargetFramework></PropertyGroup></Project>' % VERSION.split(".")[0])
        write(d + "/C.cs", "public class C { }\n")
        alone(["build"], d)


def server_race(t, warm, own_temp=False):
    """How often does the second of two builds say that the MSBuild server is unavailable, and what does that cost?"""
    tiny()
    for i in range(ROUNDS * 2):
        d = round(0.05 * (i % 10), 2)
        for name, env in (("default", {}), ("no_server", {"DOTNET_CLI_USE_MSBUILD_SERVER": "false"})):
            alone(["build"], BASE + "/tiny-a") if warm else shutdown()
            two = dict(env, TMPDIR=BASE + "/session-b") if own_temp else env
            os.makedirs(BASE + "/session-b", exist_ok=True)
            a, b = Run(["build"], BASE + "/tiny-a", env), Run(["build"], BASE + "/tiny-b", two, delay=d)
            together(a, b)
            t.look(a, b)
            for r in (a, b):
                hit = "MSBuild server unavailable" in r.out
                t.nums[f"{name}_{'with' if hit else 'without'}_message_seconds"].append(r.secs)
                if hit:
                    t.d.setdefault(f"{name}_message_at_delay", []).append(d)
    t.counts["note_rounds_per_variant"] = ROUNDS * 2


@case
def server_cold(t):
    """SDK 11: no MSBuild server is running; a build in a tiny project, a second one in another folder 0 to 0.45 seconds later"""
    server_race(t, False)


@case
def server_warm(t):
    """the same while a server from an earlier build is waiting for work"""
    server_race(t, True)


@case
def build_two_folders_no_servers(t):
    two_folders(t, ["build", "--disable-build-servers"] + M)


@case
def build_two_folders_no_msbuild_server(t):
    """DOTNET_CLI_USE_MSBUILD_SERVER=false (SDK 11 starts that server by default)"""
    two_folders(t, ["build"] + M, {"DOTNET_CLI_USE_MSBUILD_SERVER": "false"})


@case
def test_two_folders(t):
    two_folders(t, ["test"] + M, tests=True, fresh=False)


@case
def test_fixed_port(t):
    """a test that opens a fixed port, two folders"""
    ready()
    e = {"TWICE_PORT": str(PORT)}
    for _ in range(ROUNDS):
        a, b = Run(["test", "--no-build"], A, e), Run(["test", "--no-build"], B, e)
        together(a, b)
        t.look(a, b)


def same(t, one, two, delay=0.0, fresh=True, env=None, two_env=None, tests=0, check=True, edit=False):
    ready(A)
    for i in range(ROUNDS):
        if fresh:
            wipe_out(A)
        elif edit:
            who_is(A, "A")
            alone(["build"] + M, A)
            os.utime(A + "/Lib/Who.cs")
        else:
            alone(["build"] + M, A)
        d = delay[i % len(delay)] if isinstance(delay, list) else delay
        a, b = Run(one, A, env), Run(two, A, two_env or env, d)
        t.nums["at_once"].append(together(a, b))
        t.nums["first"].append(a.secs); t.nums["second"].append(b.secs)
        t.look(a, b)
        both = a.code == 0 and b.code == 0
        t.counts["both_exit_0"] += both
        if check:
            t.counts["both_exit_0_but_program_wrong"] += both and not right(A, "A")
        if tests:
            t.counts["exit_0_but_too_few_tests"] += sum(r.code == 0 and passed(r) != tests for r in (a, b) if "test" in r.args)
        after = alone(["build"] + M, A, check=False)
        t.counts["next_build_broken"] += after.code != 0 or not right(A, "A")


@case
def build_same_folder(t):
    same(t, ["build"] + M, ["build"] + M)


@case
def build_same_folder_later(t):
    """the second starts 0.5 to 3 seconds after the first"""
    same(t, ["build"] + M, ["build"] + M, delay=[0.5, 1, 1.5, 2, 3])


@case
def build_same_folder_small_change(t):
    """everything built, one source file touched, then two builds"""
    same(t, ["build"] + M, ["build"] + M, fresh=False, edit=True)


@case
def build_same_folder_nothing_to_do(t):
    same(t, ["build"] + M, ["build"] + M, fresh=False)


@case
def build_same_folder_debug_and_release(t):
    same(t, ["build"] + M, ["build", "-c", "Release"] + M)


@case
def build_same_folder_debug_and_release_restored(t):
    """restored before; both with --no-restore"""
    ready(A)
    for _ in range(ROUNDS):
        for p in os.listdir(A):
            for o in ("bin", "obj/Debug", "obj/Release"):
                if os.path.isdir(f"{A}/{p}/{o}"):
                    wipe(f"{A}/{p}/{o}")
        a, b = Run(["build", "--no-restore"] + M, A), Run(["build", "--no-restore", "-c", "Release"] + M, A)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["program_wrong"] += (a.code == 0 and not right(A, "A")) + (b.code == 0 and not right(A, "A", config="Release"))


@case
def build_same_folder_artifacts_path(t):
    """each run with --artifacts-path of its own"""
    ready(A)
    wipe_out(A)
    for _ in range(ROUNDS):
        for n in "12":
            wipe(BASE + "/art" + n)
        a, b = [Run(["build", "--artifacts-path", BASE + "/art" + n] + M, A) for n in "12"]
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["program_wrong"] += sum(not right(A, "A", out=f"{BASE}/art{n}/bin/App/debug/App.dll") for n in "12")
    t.d["left_in_the_folder"] = sorted({o for p in os.listdir(A) for o in ("bin", "obj") if os.path.isdir(f"{A}/{p}/{o}")})


@case
def test_same_folder_no_build(t):
    same(t, ["test", "--no-build"], ["test", "--no-build"], fresh=False, tests=TESTS)


@case
def test_same_folder(t):
    """everything built; dotnet test twice, which looks whether something is to be built"""
    same(t, ["test"] + M, ["test"] + M, fresh=False, tests=TESTS)


@case
def test_same_folder_small_change(t):
    same(t, ["test"] + M, ["test"] + M, fresh=False, edit=True, tests=TESTS)


@case
def build_beside_test(t):
    """dotnet test --no-build runs, one source file was touched, dotnet build starts 0.5 to 3 seconds later"""
    same(t, ["test", "--no-build"], ["build"] + M, fresh=False, edit=True, delay=[0.5, 1, 1.5, 2, 3], tests=TESTS)


@case
def clean_beside_test(t):
    same(t, ["test"] + M, ["clean"] + M, fresh=False, delay=[0.5, 1, 1.5, 2, 3], tests=TESTS, check=False)


@case
def restore_beside_build(t):
    same(t, ["build"] + M, ["restore"], delay=[0.5, 1, 1.5, 2, 3])


@case
def force_restore_beside_build(t):
    same(t, ["build", "--no-incremental"] + M, ["restore", "--force"], fresh=False, delay=[0.5, 1, 1.5, 2, 3])


@case
def edit_during_build(t):
    """A source file changes while a build runs. Does the next build see the change?"""
    ready(A)
    for i in range(ROUNDS):
        who_is(A, f"old{i}")
        a = Run(["build"] + M, A).start()
        time.sleep(0.4 + 0.1 * (i % 20))
        who_is(A, f"new{i}")
        a.join()
        n = alone(["build"] + M, A, check=False)
        t.look(a, n)
        stale = says(A).split()[0] == f"old{i}"
        t.counts["next_build_exit_0_but_old_program"] += stale and n.code == 0
        if stale:
            t.d.setdefault("old_when_edited_after_seconds", []).append(round(0.4 + 0.1 * (i % 20), 1))
            again = alone(["build"] + M, A, check=False)
            t.counts["and_still_old_after_another_build"] += again.code == 0 and says(A).split()[0] == f"old{i}"
            alone(["build", "--no-incremental"] + M, A, check=False)
            t.counts["and_still_old_after_no_incremental"] += says(A).split()[0] == f"old{i}"


@case
def edit_between_builds(t):
    """The first build runs, a source file is changed, the second build starts at once. Does the program contain the change?"""
    ready(A)
    for i in range(ROUNDS * 2):
        who_is(A, f"old{i}")
        a = Run(["build"] + M, A).start()
        d = round(0.3 + 0.15 * (i % 20), 2)
        time.sleep(d)
        who_is(A, f"new{i}")
        b = Run(["build"] + M, A)
        together(b)
        a.join()
        t.look(a, b)
        if says(A).split()[0] != f"new{i}" and a.code == 0 and b.code == 0:
            t.counts["both_exit_0_but_old_program"] += 1
            t.d.setdefault("old_when_edited_after_seconds", []).append(d)
            t.counts["and_still_old_after_another_build"] += alone(["build"] + M, A, check=False).code == 0 and says(A).split()[0] == f"old{i}"
    t.counts["note_rounds"] = ROUNDS * 2


@case
def build_same_folder_who_compiles(t):
    """everything deleted, two builds 0 to 0.9 seconds apart; how many of the 7 projects does each one compile?"""
    ready(A)
    for i in range(ROUNDS * 2):
        wipe_out(A)
        a, b = Run(["build", "-v:n"] + M, A), Run(["build", "-v:n"] + M, A, delay=0.1 * (i % 10))
        together(a, b)
        t.look(a, b)
        n = [len(re.findall(r"/bincore/csc", r.out)) for r in (a, b)]
        t.nums["compiled_by_first"].append(n[0]); t.nums["compiled_by_second"].append(n[1])
        t.d.setdefault("compiled", []).append(n)
        t.counts["program_wrong"] += not right(A, "A")
    t.counts["note_rounds"] = ROUNDS * 2


@case
def shutdown_beside_build(t):
    """dotnet build-server shutdown in folder B while folder A builds"""
    ready()
    for i in range(ROUNDS):
        alone(["build"] + M, B)
        wipe_out(A)
        a, b = Run(["build"] + M, A), Run(["build-server", "shutdown"], B, delay=[1, 2, 3, 4, 5][i % 5])
        together(a, b)
        t.look(a, b)
        t.nums["build"].append(a.secs)
        t.counts["program_wrong"] += a.code == 0 and not right(A, "A")


@case
def paused_compiler_server(t):
    """The shared compiler server is frozen (as when the terminal that started it is paused); a build in another folder"""
    ready()
    for _ in range(ROUNDS):
        alone(["build"] + M, A)
        pids = [p for p, _, k in servers() or [] if k == "compiler server"]
        if not pids:
            raise SystemExit("no compiler server found (this case needs ps)")
        wipe_out(B)
        for p in pids:
            os.kill(p, signal.SIGSTOP)
        b = Run(["build"] + M, B)
        t.nums["build"].append(together(b))
        for p in pids:
            os.kill(p, signal.SIGCONT)
        t.look(b)
        shutdown()


def first_download(t, own_temp, scratch=False):
    ready()
    for _ in range(ROUNDS):
        p = BASE + "/fresh"
        shutdown()
        wipe(p)
        wipe_out(A); wipe_out(B)
        e = {}
        for w in "ab":
            tmp = BASE + ("/t" + w if own_temp else "/t")  # stays: a server may still use it
            os.makedirs(tmp, exist_ok=True)
            e[w] = {"NUGET_PACKAGES": p + "/packages", "NUGET_HTTP_CACHE_PATH": p + "/http", "TMPDIR": tmp}
            if scratch:
                e[w]["NUGET_SCRATCH"] = p + "/scratch"
        a, b = Run(["restore"] + M, A, e["a"]), Run(["restore"] + M, B, e["b"])
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["failed_without_a_word"] += sum(r.code != 0 and not re.search("error|xception", r.out) for r in (a, b))
        for r, f, w in ((a, A, "A"), (b, B, "B")):
            if r.code == 0:
                t.counts["restore_exit_0_but_build_fails"] += alone(["build", "--no-restore"] + M, f, e["a"], check=False).code != 0 or not right(f, w)
            t.counts["next_run_alone_broken"] += alone(["build"] + M, f, e["a"], check=False).code != 0 or not right(f, w)


@case
def restore_first_download(t):
    """dotnet restore in two folders with an empty package folder"""
    first_download(t, False)


@case
def restore_first_download_own_temp(t):
    """the same, but each run has a TMPDIR (and so NuGet's lock folder, NuGetScratch) of its own"""
    first_download(t, True)


@case
def restore_first_download_own_temp_one_scratch(t):
    """a TMPDIR of its own for each run, but NUGET_SCRATCH points both to the same folder"""
    first_download(t, True, True)


@case
def server_warm_own_temp(t):
    """the same, and the second build has a TMPDIR of its own"""
    server_race(t, True, True)


def lost_temp(t, env=None, salt=False):
    """one at a time: a build starts the servers with a TMPDIR of its own, that folder is deleted, then a build elsewhere"""
    ready()
    for i in range(ROUNDS):
        shutdown()
        tmp = f"{BASE}/session{i}"
        os.makedirs(tmp, exist_ok=True)
        alone(["build"] + M, A, dict(env or {}, TMPDIR=tmp, **({"MSBUILDNODEHANDSHAKESALT": tmp} if salt else {})))
        wipe(tmp)
        wipe_out(B)
        for key, cmd in (("restore", ["restore"]), ("build", ["build"] + M), ("second_build", ["build"] + M)):
            r = alone(cmd, B, env, check=False)
            t.look(r)
            t.counts[key + "_failed"] += r.code != 0
            t.counts[key + "_failed_without_a_word"] += r.code != 0 and not r.out.strip()


@case
def server_lost_temp(t):
    """a build whose TMPDIR is deleted afterwards (a session's temporary folder); then restore and build in another folder"""
    lost_temp(t)


@case
def server_lost_temp_no_server(t):
    """the same with DOTNET_CLI_USE_MSBUILD_SERVER=false"""
    lost_temp(t, {"DOTNET_CLI_USE_MSBUILD_SERVER": "false"})


@case
def server_lost_temp_salt(t):
    """the same with MSBUILDNODEHANDSHAKESALT set to the temporary folder: servers of its own"""
    lost_temp(t, salt=True)


@case
def restore_same_folder(t):
    same(t, ["restore"], ["restore"], check=False)


@case
def restore_same_folder_force(t):
    same(t, ["restore", "--force"], ["restore", "--force"], fresh=False)


@case
def clear_cache_beside_build(t):
    """dotnet nuget locals all --clear in folder B while folder A restores and builds"""
    ready()
    for i in range(ROUNDS):
        alone(["build"] + M, B)
        wipe_out(A)
        a, b = Run(["build"] + M, A), Run(["nuget", "locals", "all", "--clear"], B, delay=[0.5, 1, 1.5, 2, 3][i % 5])
        together(a, b)
        t.look(a, b)
        t.counts["next_build_broken"] += alone(["build"] + M, A, check=False).code != 0
        t.counts["build_no_restore_in_B_broken"] += alone(["build", "--no-restore", "--no-incremental"] + M, B, check=False).code != 0
        alone(["restore"], B)


@case
def pack_same_version(t):
    """Both folders pack Lib 1.0.0 into a feed of their own; a program in each folder restores Lib 1.0.0 from its own feed.
    variant 1: one package folder for all (the default); variant 2: NUGET_PACKAGES per folder"""
    ready()
    tfm = "net%s.0" % VERSION.split(".")[0]
    for own in (False, True):
        for i in range(ROUNDS):
            wipe(BASE + "/pk")
            runs = []
            for f, w in ((A, "a"), (B, "b")):
                u = f"{BASE}/pk/{w}"
                write(u + "/Use/Use.csproj", f'<Project Sdk="Microsoft.NET.Sdk"><PropertyGroup><OutputType>Exe</OutputType><TargetFramework>{tfm}</TargetFramework></PropertyGroup><ItemGroup><PackageReference Include="Twice.Lib" Version="1.0.0" /></ItemGroup></Project>')
                write(u + "/Use/P.cs", "System.Console.WriteLine(Lib.Who.Name);\n")
                write(u + "/nuget.config", f'<configuration><packageSources><clear /><add key="here" value="{u}/feed" /><add key="nuget.org" value="https://api.nuget.org/v3/index.json" /></packageSources></configuration>')
                alone(["pack", "Lib", "-p:PackageId=Twice.Lib", "-o", u + "/feed"], f)
                e = {"NUGET_PACKAGES": u + "/packages"} if own else {"NUGET_PACKAGES": BASE + "/pk/packages"}
                runs.append(Run(["run", "--project", "Use"], u, e))
            together(*runs)
            t.look(*runs)
            got = [r.lines[-1].strip() if r.lines else "" for r in runs]
            t.counts["wrong_program_" + ("own_folder" if own else "shared_folder")] += got != ["A", "B"] and all(r.code == 0 for r in runs)
    t.counts["note_rounds_per_variant"] = ROUNDS


def web(folder, who):
    tfm = "net%s.0" % VERSION.split(".")[0]
    write(folder + "/Web.csproj", f'<Project Sdk="Microsoft.NET.Sdk.Web"><PropertyGroup><TargetFramework>{tfm}</TargetFramework><ImplicitUsings>enable</ImplicitUsings></PropertyGroup></Project>')
    write(folder + "/Program.cs", 'var app = WebApplication.CreateBuilder(args).Build();\napp.MapGet("/", () => "%s");\napp.Run();\n' % who)
    write(folder + "/Properties/launchSettings.json", json.dumps({"profiles": {"http": {"commandName": "Project", "applicationUrl": f"http://localhost:{PORT}", "environmentVariables": {"ASPNETCORE_ENVIRONMENT": "Development"}}}}))


@case
def web_run_two_folders(t):
    """dotnet run of a web project with the port in launchSettings.json, two folders; then with three ways to choose another port"""
    web(BASE + "/wa", "A"); web(BASE + "/wb", "B")
    for f in "ab":
        alone(["build"], BASE + "/w" + f)
    ways = {"as_is": ([], {}), "ASPNETCORE_URLS": ([], {"ASPNETCORE_URLS": f"http://127.0.0.1:{PORT + 1}"}),
            "--urls": (["--", "--urls", f"http://127.0.0.1:{PORT + 1}"], {}), "--no-launch-profile": (["--no-launch-profile"], {"ASPNETCORE_URLS": f"http://127.0.0.1:{PORT + 1}"})}

    def ask(port):
        try:
            return urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3).read().decode()
        except OSError:
            return "nothing"
    for name, (more, env) in ways.items():
        for _ in range(ROUNDS):
            if ask(PORT) != "nothing" or ask(PORT + 1) != "nothing":
                raise SystemExit(f"port {PORT} or {PORT + 1} is taken")
            a = Run(["run", "--no-build"], BASE + "/wa", group=True).start()
            for _ in range(60):
                time.sleep(0.25)
                if ask(PORT) == "A":
                    break
            b = Run(["run", "--no-build"] + more, BASE + "/wb", env, group=True).start()
            for _ in range(24):
                time.sleep(0.25)
                if b.code is not None or ask(PORT + 1) == "B":
                    break
            t.counts[name + ": second ended by itself"] += b.code is not None
            t.counts[name + f": port {PORT} says " + ask(PORT)] += 1
            t.counts[name + f": port {PORT + 1} says " + ask(PORT + 1)] += 1
            if b.code is not None:
                t.look(b)
            for r in (a, b):
                if r.code is None:
                    os.killpg(r.p.pid, signal.SIGINT)
                r.join()


@case
def tool_install_two(t):
    """dotnet tool install --global of two different tools at once, then of the same tool twice"""
    one, two = ("dotnet-outdated-tool", "4.6.8"), ("csharpier", "1.1.2")
    for name, x, y in (("different", one, two), ("same", one, one)):
        for _ in range(ROUNDS):
            h = BASE + "/toolhome"
            wipe(h)
            os.makedirs(h)
            e = {"DOTNET_CLI_HOME": h, "HOME": h}
            a, b = [Run(["tool", "install", "--global", n, "--version", v], BASE, e) for n, v in (x, y)]
            together(a, b)
            t.look(a, b)
            t.counts[name + "_rounds_with_a_failure"] += a.code != 0 or b.code != 0
            listed = alone(["tool", "list", "--global"], BASE, e, check=False).out
            t.counts[name + "_exit_0_but_missing"] += sum(r.code == 0 and n not in listed for r, n in ((a, x[0]), (b, y[0])))
            again = [alone(["tool", "update", "--global", n, "--version", v], BASE, e, check=False).code for n, v in {x, y}]
            t.counts[name + "_next_run_broken"] += any(again)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=10)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--keep", action="store_true")
    ap.add_argument("cases", nargs="*")
    o = ap.parse_args()
    try:
        if o.list or not o.cases:
            for n, f in CASES.items():
                print(f"{n:48}{(f.__doc__ or '').strip()}")
        else:
            if not os.path.exists(DOTNET):
                raise SystemExit("set DOTNET_ROOT to the folder of an SDK (it holds the program dotnet)")
            if servers():
                raise SystemExit("programs of this SDK are running; use an SDK of its own")
            VERSION = subprocess.run([DOTNET, "--version"], env=ENV, cwd=BASE, capture_output=True, text=True).stdout.strip()
            ROUNDS = o.rounds
            try:
                for n in o.cases:
                    t = Tally(n)
                    try:
                        CASES[n](t)
                        t.done(ROUNDS)
                    except SystemExit as x:
                        print(json.dumps({"case": n, "stopped": clean_text(str(x))}), flush=True)
            finally:
                shutdown()
                left = servers()
                if left:
                    print("still running:", left, file=sys.stderr)
    finally:
        if not o.keep if "o" in dir() else True:
            path = BASE
            if os.path.exists(MARK) and os.path.basename(path).startswith("nt-"):
                shutil.rmtree(path, ignore_errors=True)
