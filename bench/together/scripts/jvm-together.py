#!/usr/bin/env python3
"""What happens when Gradle, Maven, the Kotlin compiler or sbt run twice at the same time?

    python3 jvm-together.py [--rounds 10] [--keep] CASE [CASE ...]
    python3 jvm-together.py --list

Makes a new temporary folder with small projects (two copies, A and B, whose jars
say A and B) and a home folder, caches and a local repository of its own, runs each
case there and prints one JSON line per case. Deletes only that folder.
Needs JAVA_HOME and, on PATH, those of gradle, mvn and sbt whose cases you run.
The first build downloads libraries and plugins. macOS and Linux.
"""
import argparse, collections, json, os, re, shutil, signal, statistics, subprocess, sys, tempfile, threading, time, zipfile

BASE = os.path.realpath(tempfile.mkdtemp(prefix="jt-", dir=os.environ.get("JVM_TOGETHER_DIR")))
MARK = os.path.join(BASE, ".made-by-jvm-together")
open(MARK, "w").close()
HOME = os.path.join(BASE, "home")
os.makedirs(HOME)
PORT = 8783
CLASSES = 150
ROUNDS = 10
JUNIT = "5.13.4"
KOTLIN = "2.5.0"

ENV = {k: v for k, v in os.environ.items() if not re.match(r"GRADLE_|MAVEN_|MVN_|SBT_|JAVA_OPTS|JAVA_TOOL|JDK_|XDG_|COURSIER", k)}
ENV.update(HOME=HOME, GRADLE_USER_HOME=HOME + "/.gradle", JAVA_TOOL_OPTIONS="-Duser.home=" + HOME, TERM="dumb", LC_ALL="en_US.UTF-8",
           SBT_GLOBAL_SERVER_DIR=BASE + "/s")   # sbt's socket must have a path of at most 103 letters: use a short JVM_TOGETHER_DIR


def wipe(path):
    """Delete a folder, but only below the temporary folder this script made."""
    path = os.path.realpath(path)
    if not (os.path.exists(MARK) and BASE and path.startswith(BASE + os.sep)):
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


def java_sources(folder, who):
    lib, app = folder + "/lib/src/main/java/lib", folder + "/app/src"
    write(lib + "/Who.java", 'package lib;\npublic class Who { public static String who() { return "%s"; } }\n' % who)
    for i in range(CLASSES):
        write(f"{lib}/C{i}.java", f"package lib;\npublic class C{i} {{ public static int n(int x) {{ return x + {i}; }}\n" + "".join(
            f"  public static java.util.List<Integer> l{j}(java.util.List<Integer> a) {{ return a.stream().map(x -> x + {j}).sorted().toList(); }}\n" for j in range(12)) + "}\n")
    write(app + "/main/java/app/Main.java", 'package app;\npublic class Main { public static void main(String[] a) { System.out.println(lib.Who.who()); } }\n')
    for t in range(6):
        write(f"{app}/test/java/app/T{t}Test.java", f"""package app;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;
class T{t}Test {{
  @Test void slow() throws Exception {{ Thread.sleep(400); assertEquals({t} + 1, lib.C{t}.n(1)); }}
  @Test void lib_is_from_this_folder() {{ assertEquals("{who}", lib.Who.who()); }}
}}
""")
    write(app + "/test/java/app/PortTest.java", """package app;
import org.junit.jupiter.api.Test;
class PortTest {
  @Test void server() throws Exception {
    String p = System.getenv("TWICE_PORT");
    if (p == null) return;
    try (var s = new java.net.ServerSocket(Integer.parseInt(p), 1, java.net.InetAddress.getLoopbackAddress())) { Thread.sleep(1500); }
  }
}
""")


TESTS = 13  # in the module app


class Run:
    def __init__(self, args, cwd, env=None, delay=0.0):
        self.args, self.cwd, self.delay = args, cwd, delay
        self.env = dict(ENV, **(env or {}))
        self.lines, self.code, self.secs, self.pid = [], None, None, None

    def start(self):
        def work():
            time.sleep(self.delay)
            t0 = time.monotonic()
            p = subprocess.Popen(self.args, cwd=self.cwd, env=self.env, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            self.pid = p.pid
            for line in p.stdout:
                if "Picked up JAVA_TOOL_OPTIONS" not in line:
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
    s = s.replace(BASE, "<tmp>")
    s = re.sub(r"(PID|pid:?|process) ?\d+", r"\1 N", s)
    return re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+\S*", "TIME", s)


INTERESTING = re.compile(r"lock|Lock|\bERROR\b|rror:|What went wrong|Could not|Unable to|Cannot|Exception|FAILED|corrupt|in use|disappeared|stopped|waiting|Waiting|incompatible|already", )


BORING = re.compile(r"\sat [\w.$/]+\(|Re-run Maven|re-run Maven|\[Help 1\] http|For more information|After correcting|mvn <args>|^\[ERROR\]\s*(-> \[Help 1\])?\s*$")


class Tally:
    def __init__(self, case):
        self.d = collections.OrderedDict(case=case, rounds=0)
        self.msgs, self.counts = collections.Counter(), collections.Counter()
        self.nums, self.samples = collections.defaultdict(list), []
        self.next_samples = []

    def look(self, *runs):
        bad = False
        for r in runs:
            self.counts["exit_nonzero"] += r.code != 0
            bad = bad or r.code != 0
            for l in {clean_text(x.strip())[:300] for _, x in r.lines if INTERESTING.search(x) and not BORING.search(x)}:
                self.msgs[l] += 1
            if r.code != 0 and len(self.samples) < 6:
                s = clean_text(r.out)[-2500:]
                key = re.sub(r"\d+", "", s[:400])
                if key not in [k for k, _ in self.samples]:
                    self.samples.append((key, s))
        self.counts["rounds_with_a_failure"] += bad

    def after(self, run_again, right):
        """The next run alone: does it work, and if not, does one more, or is the folder stuck?"""
        r = run_again()
        ok = right()
        self.counts["next_run_broken"] += r.code != 0 or not ok
        self.counts["next_run_exit_0_but_jar_wrong"] += r.code == 0 and not ok
        if r.code != 0 or not ok:
            r2 = run_again()
            self.counts["still_broken_the_run_after"] += r2.code != 0 or not right()
            self.next_samples.append(f"exit {r.code}, then exit {r2.code}\n" + clean_text(r.out)[-1500:])

    def done(self, rounds):
        self.d["rounds"] = rounds
        self.d.update(self.counts)
        for k, v in self.nums.items():
            self.d[k + "_median"] = round(statistics.median(v), 2)
            self.d[k + "_max"] = round(max(v), 2)
        self.d["messages"] = self.msgs.most_common(12)
        if self.samples:
            self.d["samples"] = [s for _, s in self.samples]
        if self.next_samples:
            self.d["next_run_samples"] = self.next_samples[:4]
        print(json.dumps(self.d, ensure_ascii=False), flush=True)


CASES = collections.OrderedDict()


def case(f):
    CASES[f.__name__.replace("_", "-")] = f
    return f


def jar_says(path, who, classes=CLASSES + 1):
    """Is it a whole jar with every class, and is Who the right one?"""
    try:
        with zipfile.ZipFile(path) as z:
            if z.testzip():
                return False
            names = [n for n in z.namelist() if n.endswith(".class")]
            return len(names) == classes and (b"\x01\x00\x01" + who.encode()) in z.read("lib/Who.class")
    except (OSError, zipfile.BadZipFile, KeyError):
        return False


def reported_tests(folder):
    n = 0
    for f in os.listdir(folder) if os.path.isdir(folder) else []:
        if f.endswith(".xml"):
            m = re.search(r'<testsuite [^>]*?\btests="(\d+)"', open(os.path.join(folder, f), errors="replace").read())
            n += int(m.group(1)) if m else 0
    return n


# ---------------------------------------------------------------- Gradle
GA, GB = BASE + "/gradle/a", BASE + "/gradle/b"
G = ["gradle", "--console=plain", "--max-workers=2"]


def gradle_project(folder, who):
    if os.path.exists(folder):
        return
    java_sources(folder, who)
    write(folder + "/settings.gradle", 'rootProject.name = "shop"\ninclude "lib", "app"\n')
    write(folder + "/gradle.properties", "org.gradle.daemon.idletimeout=600000\n")
    write(folder + "/build.gradle", """subprojects {
  apply plugin: 'java-library'
  apply plugin: 'maven-publish'
  group = 'org.example'; version = '1.0-SNAPSHOT'
  repositories { if (providers.gradleProperty('fromLocal').isPresent()) mavenLocal(); mavenCentral() }
  publishing { publications { maven(MavenPublication) { from components.java } } }
}
""")
    write(folder + "/lib/build.gradle", "dependencies { api 'com.google.guava:guava:33.4.8-jre'; api 'org.apache.commons:commons-lang3:3.18.0' }\n")
    write(folder + "/app/build.gradle", """dependencies {
  if (providers.gradleProperty('fromLocal').isPresent()) implementation 'org.example:lib:1.0-SNAPSHOT' else implementation project(':lib')
  testImplementation 'org.junit.jupiter:junit-jupiter:%s'
  testRuntimeOnly 'org.junit.platform:junit-platform-launcher'
}
test { useJUnitPlatform() }
""" % JUNIT)


def gradle_ready():
    for f, w in ((GA, "A"), (GB, "B")):
        gradle_project(f, w)
        alone(G + ["clean", "build"], f)   # clean: an earlier case may have left the folder broken


def gradle_wipe(folder):
    for m in ("lib", "app"):
        wipe(f"{folder}/{m}/build")
    wipe(folder + "/build")


def gradle_right(folder, who):
    return jar_says(folder + "/lib/build/libs/lib-1.0-SNAPSHOT.jar", who)


def gradle_daemons():
    out = subprocess.run(["gradle", "--status"], cwd=GA, env=ENV, capture_output=True, text=True).stdout
    return [int(m) for m in re.findall(r"^\s*(\d+)\s+(?:IDLE|BUSY)", out, re.M)]


def rss(pids):
    """Megabytes in memory; -1 where ps may not be started (in a macOS sandbox)"""
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", ",".join(map(str, pids))], capture_output=True, text=True).stdout if pids else ""
    except PermissionError:
        return -1
    return sum(int(x) for x in out.split()) / 1024


def javas(word):
    """Process numbers of Java programs of this trial whose command line contains the word"""
    out = subprocess.run(["jps", "-lvm"], capture_output=True, text=True).stdout
    return [int(l.split()[0]) for l in out.splitlines() if word in l and BASE in l]


@case
def gradle_two_folders(t):
    """gradle build (outputs deleted) in two folders, one after the other and at once"""
    gradle_ready()
    alone(["gradle", "--stop"], GA)
    for i in range(ROUNDS):
        gradle_wipe(GA); gradle_wipe(GB)
        a, b = alone(G + ["build"], GA), alone(G + ["build"], GB)
        t.nums["one_after_the_other"].append(a.secs + b.secs)
        if i == 0:
            t.d["daemons_after_one_after_the_other"] = len(gradle_daemons())
            t.d["daemons_mb_after_one_after_the_other"] = round(rss(gradle_daemons()))
        gradle_wipe(GA); gradle_wipe(GB)
        a, b = Run(G + ["build"], GA), Run(G + ["build"], GB)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_jar"] += (not gradle_right(GA, "A")) + (not gradle_right(GB, "B"))
        t.counts["wrong_test_count"] += (reported_tests(GA + "/app/build/test-results/test") != TESTS) + (reported_tests(GB + "/app/build/test-results/test") != TESTS)
    t.d["daemons_after_at_once"] = len(gradle_daemons())
    t.d["daemons_mb_after_at_once"] = round(rss(gradle_daemons()))


@case
def gradle_first_download(t):
    """gradle build in two folders with an empty GRADLE_USER_HOME"""
    gradle_ready()
    for i in range(ROUNDS):
        home = f"{BASE}/fresh-gradle"
        wipe(home)
        gradle_wipe(GA); gradle_wipe(GB)
        e = {"GRADLE_USER_HOME": home}
        a, b = Run(G + ["build", "-x", "test"], GA, e), Run(G + ["build", "-x", "test"], GB, e)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_jar"] += (not gradle_right(GA, "A")) + (not gradle_right(GB, "B"))
        t.counts["next_run_broken"] += alone(G + ["build", "-x", "test", "--offline"], GA, e, check=False).code != 0
        alone(["gradle", "--stop"], GA, e)


def gradle_same(t, one, two, delay=0.0, fresh=True, tests=True, env=None, two_env=None, folder=None, who="A"):
    f = folder or GA
    gradle_ready()
    for _ in range(ROUNDS):
        if fresh:
            gradle_wipe(f)
        else:
            alone(G + ["build"], f)
        a, b = Run(G + one, f, env), Run(G + two, f, two_env or env, delay)
        t.nums["at_once"].append(together(a, b))
        t.nums["first"].append(a.secs); t.nums["second"].append(b.secs)
        t.look(a, b)
        both = a.code == 0 and b.code == 0
        t.counts["both_exit_0"] += both
        if "clean" not in two:
            t.counts["both_exit_0_but_jar_wrong"] += both and not gradle_right(f, who)
            if tests:
                t.counts["both_exit_0_but_test_report_incomplete"] += both and reported_tests(f + "/app/build/test-results/test") != TESTS
        t.after(lambda: alone(G + ["build"], f, check=False), lambda: gradle_right(f, who))


@case
def gradle_same_folder_build_build(t):
    gradle_same(t, ["build"], ["build"])


@case
def gradle_fresh_checkout_build_build(t):
    """a new checkout, never built: gradle classes twice at once, then alone, then clean"""
    gradle_ready()
    cmd = G + ["testClasses", "jar"]
    for i in range(ROUNDS):
        f = f"{BASE}/gradle/fresh{i}"
        gradle_project(f, "A")
        a, b = Run(cmd, f), Run(cmd, f)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        both = a.code == 0 and b.code == 0
        t.counts["both_exit_0"] += both
        t.counts["both_exit_0_but_jar_wrong"] += both and not gradle_right(f, "A")
        before = t.counts["next_run_broken"]
        t.after(lambda: alone(cmd, f, check=False), lambda: gradle_right(f, "A"))
        if t.counts["next_run_broken"] > before:
            alone(["gradle", "--stop"], f)
            r = alone(cmd, f, check=False)
            t.counts["still_broken_with_a_new_daemon"] += r.code != 0 or not gradle_right(f, "A")
            t.counts["repaired_by_clean"] += alone(G + ["clean"] + cmd[3:], f, check=False).code == 0 and gradle_right(f, "A")
        wipe(f)


@case
def gradle_same_folder_build_build_later(t):
    """the second starts one second after the first"""
    gradle_same(t, ["build"], ["build"], delay=1.0)


@case
def gradle_same_folder_test_test(t):
    """everything compiled; two times: test --rerun"""
    gradle_same(t, ["test", "--rerun"], ["test", "--rerun"], fresh=False, delay=0.5)


@case
def gradle_same_folder_two_filters(t):
    """gradle test --tests X beside gradle test --tests Y"""
    gradle_same(t, ["app:test", "--rerun", "--tests", "*T1Test"], ["app:test", "--rerun", "--tests", "*T2Test"], fresh=False, tests=False)


@case
def gradle_same_folder_clean_beside_test(t):
    gradle_same(t, ["test", "--rerun"], ["clean"], fresh=False, delay=1.5)


@case
def gradle_same_folder_clean_build_twice(t):
    gradle_same(t, ["clean", "build"], ["clean", "build"], delay=1.0)


@case
def gradle_same_folder_configuration_cache(t):
    gradle_same(t, ["build", "--configuration-cache"], ["build", "--configuration-cache"], delay=1.0)


@case
def gradle_same_folder_own_build_dir(t):
    """the second with build and project cache folders of its own (init script)"""
    write(BASE + "/second.gradle", "allprojects { layout.buildDirectory = file(\"$projectDir/build-second\") }\n")
    gradle_same(t, ["clean", "build"], ["clean", "build", "-I", BASE + "/second.gradle", "--project-cache-dir", GA + "/.gradle-second"], delay=1.0)


@case
def gradle_stop_in_the_other_folder(t):
    """gradle --stop in folder B while folder A builds"""
    gradle_ready()
    for _ in range(ROUNDS):
        a, b = Run(G + ["test", "--rerun"], GA), Run(["gradle", "--stop"], GB, delay=2.0)
        together(a, b)
        t.look(a, b)
        t.counts["build_in_A_failed"] += a.code != 0
        t.counts["next_run_broken"] += alone(G + ["build"], GA, check=False).code != 0


@case
def gradle_stop_own_registry(t):
    """the same, but folder B has a daemon registry of its own"""
    gradle_ready()
    e = {"GRADLE_OPTS": "-Dorg.gradle.daemon.registry.base=" + BASE + "/registry-b"}
    alone(G + ["build"], GB, e)
    for _ in range(ROUNDS):
        a, b = Run(G + ["test", "--rerun"], GA), Run(["gradle", "--stop"], GB, e, delay=2.0)
        together(a, b)
        t.look(a, b)
        t.counts["build_in_A_failed"] += a.code != 0


@case
def gradle_no_daemon_stop(t):
    """gradle --stop beside a build with --no-daemon"""
    gradle_ready()
    for _ in range(ROUNDS):
        a, b = Run(G + ["test", "--rerun", "--no-daemon"], GA), Run(["gradle", "--stop"], GB, delay=4.0)
        together(a, b)
        t.look(a, b)
        t.counts["build_in_A_failed"] += a.code != 0


@case
def gradle_paused_holder(t):
    """folder A's build is frozen (SIGSTOP, as when somebody pauses it); folder B builds"""
    gradle_ready()
    for _ in range(ROUNDS):
        alone(["gradle", "--stop"], GA)
        gradle_wipe(GA); gradle_wipe(GB)
        a = Run(G + ["test", "--rerun"], GA).start()
        time.sleep(4)
        pids = gradle_daemons()
        for p in pids:
            os.kill(p, signal.SIGSTOP)
        b = Run(G + ["build"], GB).start()
        b.thread.join(150)   # Gradle gives up after 60 seconds
        t.counts["second_still_waiting_after_150s"] += b.thread.is_alive()
        for p in pids:
            os.kill(p, signal.SIGCONT)
        b.join(); a.join()
        t.nums["second"].append(b.secs)
        t.look(b)
        t.counts["first_failed_after_going_on"] += a.code != 0


@case
def gradle_fixed_port(t):
    """a test that opens a fixed port, two folders"""
    gradle_ready()
    e = {"TWICE_PORT": str(PORT)}
    for _ in range(ROUNDS):
        a, b = Run(G + ["app:test", "--rerun", "--tests", "*PortTest"], GA, e), Run(G + ["app:test", "--rerun", "--tests", "*PortTest"], GB, e)
        together(a, b)
        t.look(a, b)


@case
def gradle_maven_local(t):
    """publishToMavenLocal in both folders, then folder A tests against the library in ~/.m2"""
    gradle_ready()
    for _ in range(ROUNDS):
        a, b = Run(G + ["lib:publishToMavenLocal"], GA), Run(G + ["lib:publishToMavenLocal"], GB)
        together(a, b)
        t.look(a, b)
        c = Run(G + ["app:test", "--rerun", "-PfromLocal"], GA)
        d = Run(G + ["app:test", "--rerun", "-PfromLocal"], GB)
        together(c, d)
        t.counts["one_of_two_tests_other_folders_library"] += (c.code != 0) != (d.code != 0)
        t.look(c, d)


# ---------------------------------------------------------------- Kotlin
KA, KB = BASE + "/kotlin/a", BASE + "/kotlin/b"


def kotlin_project(folder, who):
    if os.path.exists(folder):
        return
    write(folder + "/settings.gradle.kts", 'rootProject.name = "kshop"\n')
    write(folder + "/build.gradle.kts", 'plugins { kotlin("jvm") version "%s" }\nrepositories { mavenCentral() }\n' % KOTLIN)
    src = folder + "/src/main/kotlin/lib"
    write(src + "/Who.kt", 'package lib\nclass Who { fun who() = "%s" }\n' % who)
    for i in range(CLASSES):
        write(f"{src}/C{i}.kt", f"package lib\nclass C{i}(val other: C{(i + 1) % CLASSES}?) {{\n" + "".join(
            f"  fun l{j}(a: List<Int>) = a.map {{ it + {j} }}.filter {{ it % 2 == 0 }}.groupBy {{ it % 7 }}.mapValues {{ (_, v) -> v.sum() }}\n" for j in range(8)) + "}\n")


def kotlin_ready():
    for f, w in ((KA, "A"), (KB, "B")):
        kotlin_project(f, w)
        alone(G + ["clean", "build"], f)


def kotlin_right(folder, who):
    return jar_says(folder + "/build/libs/kshop.jar", who)


def kotlin_daemons():
    return javas("KotlinCompileDaemon")


@case
def kotlin_two_folders(t):
    """gradle build of a Kotlin project in two folders"""
    kotlin_ready()
    for _ in range(ROUNDS):
        wipe(KA + "/build"); wipe(KB + "/build")
        a, b = alone(G + ["build"], KA), alone(G + ["build"], KB)
        t.nums["one_after_the_other"].append(a.secs + b.secs)
        wipe(KA + "/build"); wipe(KB + "/build")
        a, b = Run(G + ["build"], KA), Run(G + ["build"], KB)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_jar"] += (not kotlin_right(KA, "A")) + (not kotlin_right(KB, "B"))
        k = kotlin_daemons()
        t.nums["kotlin_daemons"].append(len(k)); t.nums["kotlin_daemons_mb"].append(rss(k))
    alone(["gradle", "--stop"], KA)
    time.sleep(3)
    t.d["kotlin_daemons_3s_after_gradle_stop"] = len(kotlin_daemons())


def kotlin_same(t, one, two, delay=0.0, fresh=True):
    kotlin_ready()
    for i in range(ROUNDS):
        if fresh:
            wipe(KA + "/build")
        else:
            write(KA + "/src/main/kotlin/lib/C3.kt", open(KB + "/src/main/kotlin/lib/C3.kt").read().replace("class C3(", f"class C3(val r{i}: Int, ") + f"\nfun top{i}() = {i}\n")
            write(KA + "/src/main/kotlin/lib/Who.kt", 'package lib\nclass Who { fun who() = "A"; fun n() = %d }\n' % i)
        a, b = Run(G + one, KA), Run(G + two, KA, delay=delay)
        t.nums["at_once"].append(together(a, b))
        t.nums["first"].append(a.secs); t.nums["second"].append(b.secs)
        t.look(a, b)
        both = a.code == 0 and b.code == 0
        t.counts["both_exit_0"] += both
        t.counts["both_exit_0_but_jar_wrong"] += both and not kotlin_right_n(KA, "A", 0 if fresh else 1)
        t.after(lambda: alone(G + ["build"], KA, check=False), lambda: kotlin_right_n(KA, "A", 0 if fresh else 1))


def kotlin_right_n(folder, who, extra):
    return jar_says(folder + "/build/libs/kshop.jar", who, CLASSES + 1 + extra) or jar_says(folder + "/build/libs/kshop.jar", who)


@case
def kotlin_same_folder_build_build(t):
    kotlin_same(t, ["build"], ["build"])


@case
def kotlin_same_folder_build_build_later(t):
    kotlin_same(t, ["build"], ["build"], delay=1.0)


@case
def kotlin_same_folder_after_an_edit(t):
    """incremental: a file changed, two builds at once"""
    kotlin_same(t, ["build"], ["build"], delay=0.3, fresh=False)


# ---------------------------------------------------------------- Maven
MA, MB = BASE + "/maven/a", BASE + "/maven/b"
M = ["mvn", "-B", "-ntp"]
M2 = HOME + "/.m2/repository"
PLUGINS = {"clean": "3.5.0", "resources": "3.3.1", "compiler": "3.14.0", "surefire": "3.5.3", "jar": "3.4.2", "install": "3.1.4"}
FILE_LOCK = ["-Daether.syncContext.named.factory=file-lock", "-Daether.syncContext.named.nameMapper=file-gav"]


def maven_project(folder, who):
    if os.path.exists(folder):
        return
    java_sources(folder, who)
    head = '<project xmlns="http://maven.apache.org/POM/4.0.0"><modelVersion>4.0.0</modelVersion>'
    plug = "".join(f"<plugin><artifactId>maven-{k}-plugin</artifactId><version>{v}</version></plugin>" for k, v in PLUGINS.items())
    write(folder + "/pom.xml", head + "<groupId>org.example</groupId><artifactId>shop</artifactId><version>1.0-SNAPSHOT</version><packaging>pom</packaging>"
          "<properties><maven.compiler.release>17</maven.compiler.release><project.build.sourceEncoding>UTF-8</project.build.sourceEncoding></properties>"
          f"<modules><module>lib</module><module>app</module></modules><build><pluginManagement><plugins>{plug}</plugins></pluginManagement></build></project>")
    parent = "<parent><groupId>org.example</groupId><artifactId>shop</artifactId><version>1.0-SNAPSHOT</version></parent>"
    write(folder + "/lib/pom.xml", head + parent + "<artifactId>lib</artifactId><dependencies>"
          "<dependency><groupId>com.google.guava</groupId><artifactId>guava</artifactId><version>33.4.8-jre</version></dependency>"
          "<dependency><groupId>org.apache.commons</groupId><artifactId>commons-lang3</artifactId><version>3.18.0</version></dependency></dependencies></project>")
    write(folder + "/app/pom.xml", head + parent + "<artifactId>app</artifactId><dependencies>"
          "<dependency><groupId>org.example</groupId><artifactId>lib</artifactId><version>1.0-SNAPSHOT</version></dependency>"
          f"<dependency><groupId>org.junit.jupiter</groupId><artifactId>junit-jupiter</artifactId><version>{JUNIT}</version><scope>test</scope></dependency></dependencies></project>")


def maven_ready():
    for f, w in ((MA, "A"), (MB, "B")):
        maven_project(f, w)
        alone(M + ["install"], f)


def maven_wipe(folder):
    wipe(folder + "/lib/target"); wipe(folder + "/app/target")


def maven_right(folder, who):
    return jar_says(folder + "/lib/target/lib-1.0-SNAPSHOT.jar", who)


@case
def maven_two_folders(t):
    """mvn package in two folders"""
    maven_ready()
    for _ in range(ROUNDS):
        maven_wipe(MA); maven_wipe(MB)
        a, b = alone(M + ["package"], MA), alone(M + ["package"], MB)
        t.nums["one_after_the_other"].append(a.secs + b.secs)
        maven_wipe(MA); maven_wipe(MB)
        a, b = Run(M + ["package"], MA), Run(M + ["package"], MB)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_jar"] += (not maven_right(MA, "A")) + (not maven_right(MB, "B"))
        t.counts["wrong_test_count"] += (reported_tests(MA + "/app/target/surefire-reports") != TESTS) + (reported_tests(MB + "/app/target/surefire-reports") != TESTS)


def maven_module(t, first, module, env=None, extra_a=(), extra_b=()):
    """both folders install, then both test only the module app"""
    maven_ready()
    for _ in range(ROUNDS):
        a, b = Run(M + first + list(extra_a), MA), Run(M + first + list(extra_b), MB)
        together(a, b)
        t.look(a, b)
        c, d = Run(M + module + list(extra_a), MA), Run(M + module + list(extra_b), MB)
        t.nums["at_once"].append(together(c, d))
        t.look(c, d)
        t.counts["a_folder_tested_the_others_library"] += ("expected: <A> but was: <B>" in c.out) + ("expected: <B> but was: <A>" in d.out)


@case
def maven_install_then_one_module(t):
    """mvn install in both folders, then mvn -pl app test in both"""
    maven_module(t, ["install", "-DskipTests"], ["-pl", "app", "test"])


@case
def maven_install_then_also_make(t):
    """the same with -am, which builds lib from this folder too"""
    maven_module(t, ["install", "-DskipTests"], ["-pl", "app", "-am", "test"])


@case
def maven_install_own_head(t):
    """the same with a local repository in two parts: own head, shared tail"""
    def e(n):
        return [f"-Dmaven.repo.local={BASE}/m2-head-{n}", f"-Dmaven.repo.local.tail={M2}"]
    maven_module(t, ["install", "-DskipTests"], ["-pl", "app", "test"], extra_a=e("a"), extra_b=e("b"))


@case
def maven_install_own_prefix(t):
    """the same with one local repository, but a folder per worktree in it for what is installed locally"""
    def e(n):
        return ["-Daether.enhancedLocalRepository.split=true", "-Daether.enhancedLocalRepository.localPrefix=worktree-" + n]
    maven_module(t, ["install", "-DskipTests"], ["-pl", "app", "test"], extra_a=e("a"), extra_b=e("b"))


@case
def maven_install_beside_module_tests(t):
    """folder A installs again and again while folder A's module app is tested: a half-written jar?"""
    maven_ready()
    for _ in range(ROUNDS):
        a, b = Run(M + ["install", "-DskipTests"], MB), Run(M + ["-pl", "app", "test"], MB, delay=0.5)
        together(a, b)
        t.look(a, b)


def maven_first(t, extra, repo_name):
    maven_ready()
    # everything the build needs is served from a copy on disk, so that repeated rounds don't load Maven Central
    write(BASE + "/mirror.xml", f"<settings><mirrors><mirror><id>copy</id><mirrorOf>*</mirrorOf><url>file://{BASE}/mirror</url></mirror></mirrors></settings>")
    if not os.path.exists(BASE + "/mirror"):
        shutil.copytree(M2, BASE + "/mirror", ignore=shutil.ignore_patterns("example", "_remote.repositories", "*.lastUpdated", "maven-metadata-*"))
    for _ in range(ROUNDS):
        repo = f"{BASE}/{repo_name}"
        wipe(repo); maven_wipe(MA); maven_wipe(MB)
        e = ["-s", BASE + "/mirror.xml", "-Dmaven.repo.local=" + repo] + extra
        a, b = Run(M + ["package"] + e, MA), Run(M + ["package"] + e, MB)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["wrong_jar"] += (not maven_right(MA, "A")) + (not maven_right(MB, "B"))
        t.counts["next_run_broken"] += alone(M + ["package", "-o"] + e, MA, check=False).code != 0
        broken = 0
        for root, _, files in os.walk(repo):
            for f in files:
                want = root.replace(repo, BASE + "/mirror") + "/" + f
                if f.endswith((".jar", ".pom")) and os.path.exists(want):
                    broken += open(root + "/" + f, "rb").read() != open(want, "rb").read()
        t.counts["damaged_files_in_repository"] += broken


@case
def maven_first_download(t):
    """mvn package in two folders with an empty local repository"""
    maven_first(t, [], "m2-fresh")


@case
def maven_first_download_file_lock(t):
    maven_first(t, FILE_LOCK, "m2-fresh-locked")


def maven_both_install(t, extra=()):
    maven_ready()
    for _ in range(ROUNDS):
        cmd = M + ["install", "-DskipTests"] + list(extra)
        a, b = Run(cmd, MA), Run(cmd, MB)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        jar = M2 + "/org/example/lib/1.0-SNAPSHOT/lib-1.0-SNAPSHOT.jar"
        x, y = jar_says(jar, "A"), jar_says(jar, "B")
        t.counts["installed_is_A"] += x; t.counts["installed_is_B"] += y; t.counts["installed_is_broken"] += not (x or y)


@case
def maven_install_install(t):
    """mvn install of the same version in two folders at once: is the installed jar whole?"""
    maven_both_install(t)


@case
def maven_install_install_file_lock(t):
    """the same with locks between processes"""
    maven_both_install(t, FILE_LOCK)


def maven_same(t, one, two, delay=0.0, fresh=True, tests=True):
    maven_ready()
    for _ in range(ROUNDS):
        if fresh:
            maven_wipe(MA)
        else:
            alone(M + ["package"], MA)
        a, b = Run(M + one, MA), Run(M + two, MA, delay=delay)
        t.nums["at_once"].append(together(a, b))
        t.nums["first"].append(a.secs); t.nums["second"].append(b.secs)
        t.look(a, b)
        both = a.code == 0 and b.code == 0
        t.counts["both_exit_0"] += both
        if "clean" not in two[-1:]:
            t.counts["both_exit_0_but_jar_wrong"] += both and "package" in one and not maven_right(MA, "A")
            if tests:
                t.counts["both_exit_0_but_test_report_incomplete"] += both and reported_tests(MA + "/app/target/surefire-reports") != TESTS
        t.after(lambda: alone(M + ["package"], MA, check=False), lambda: maven_right(MA, "A"))


@case
def maven_same_folder_package_package(t):
    maven_same(t, ["package"], ["package"])


@case
def maven_same_folder_package_package_later(t):
    maven_same(t, ["package"], ["package"], delay=1.0)


@case
def maven_same_folder_test_beside_package(t):
    """compiled already"""
    maven_same(t, ["package"], ["test"], fresh=False)


@case
def maven_same_folder_clean_package_twice(t):
    maven_same(t, ["clean", "package"], ["clean", "package"], delay=1.5)


@case
def maven_same_folder_own_target(t):
    """the second builds into a folder of its own (needs one line in the pom)"""
    maven_ready()
    pom = open(MA + "/pom.xml").read()
    write(MA + "/pom.xml", pom.replace("<build><plug", "<build><directory>${project.basedir}/${out}</directory><plug").replace("<properties>", "<properties><out>target</out>"))
    try:
        maven_same(t, ["clean", "package"], ["-Dout=target-second", "clean", "package"], delay=1.5)
    finally:
        write(MA + "/pom.xml", pom)


@case
def maven_fixed_port(t):
    maven_ready()
    e = {"TWICE_PORT": str(PORT)}
    for _ in range(ROUNDS):
        c = M + ["-pl", "app", "-am", "test", "-Dtest=PortTest", "-Dsurefire.failIfNoSpecifiedTests=false"]
        a, b = Run(c, MA, e), Run(c, MB, e)
        together(a, b)
        t.look(a, b)


# ---------------------------------------------------------------- sbt
SA, SB = BASE + "/sbt/a", BASE + "/sbt/b"
SBT, SCALA = "2.1.4", "3.8.4"
S = ["sbt", "--batch", "--no-colors"]


def sbt_project(folder, who):
    if os.path.exists(folder):
        return
    write(folder + "/project/build.properties", f"sbt.version={SBT}\n")
    write(folder + "/build.sbt", f"""scalaVersion := "{SCALA}"
lazy val lib = project
lazy val app = project.dependsOn(lib).settings(libraryDependencies += "org.scalameta" %% "munit" % "1.1.1" % Test)
lazy val root = (project in file(".")).aggregate(lib, app)
""")
    src = folder + "/lib/src/main/scala/lib"
    write(src + "/Who.scala", f'package lib\nobject Who {{ def who = "{who}" }}\n')
    for i in range(60):
        write(f"{src}/C{i}.scala", f"package lib\nclass C{i}(val other: Option[C{(i + 1) % 60}]) {{\n" + "".join(
            f"  def l{j}(a: List[Int]) = a.map(_ + {j}).filter(_ % 2 == 0).groupBy(_ % 7).view.mapValues(_.sum).toMap\n" for j in range(6)) + "}\n")
    for i in range(4):
        write(f"{folder}/app/src/test/scala/T{i}Suite.scala", f"""class T{i}Suite extends munit.FunSuite {{
  test("slow") {{ Thread.sleep(400) }}
  test("lib is from this folder") {{ assertEquals(lib.Who.who, "{who}") }}
}}
""")
    write(folder + "/app/src/test/scala/PortSuite.scala", """class PortSuite extends munit.FunSuite {
  test("server") {
    Option(System.getenv("TWICE_PORT")).foreach { p =>
      val s = java.net.ServerSocket(p.toInt, 1, java.net.InetAddress.getLoopbackAddress); Thread.sleep(1500); s.close() }
  }
}
""")


def sbt_ready():
    for f, w in ((SA, "A"), (SB, "B")):
        sbt_project(f, w)
        alone(S + ["testFull"], f)


def sbt_tests_ok(r, n=9):
    return r.code == 0 and len(re.findall(r"^(?:\[info\] )? *\+ ", r.out, re.M)) == n and "[success]" in r.out


def sbt_servers():
    return javas("sbt-launch")


def sbt_bye():
    for f in (SA, SB):
        if os.path.exists(f):
            alone(S + ["shutdown"], f, check=False)


def sbt_pair(t, one, two, fa, fb, delay=0.0, env=None, count=True, serial=False):
    sbt_ready()
    for i in range(ROUNDS):
        def edit():
            for f in {fa, fb}:   # a real change, so that something is compiled
                write(f + "/lib/src/main/scala/lib/Edit.scala", f"package lib\nobject Edit {{ def n = {time.time_ns()}L }}\n")
        if serial:
            edit()
            a, b = alone(S + one, fa, env), alone(S + two, fb, env)
            t.nums["one_after_the_other"].append(a.secs + b.secs)
        edit()
        a, b = Run(S + one, fa, env), Run(S + two, fb, env, delay)
        t.nums["at_once"].append(together(a, b))
        t.nums["first"].append(a.secs); t.nums["second"].append(b.secs)
        t.look(a, b)
        if count:
            t.counts["exit_0_but_tests_missing"] += (a.code == 0 and not sbt_tests_ok(a)) + (b.code == 0 and not sbt_tests_ok(b))
        k = sbt_servers()
        t.nums["servers"].append(len(k)); t.nums["servers_mb"].append(rss(k))


@case
def sbt_two_folders(t):
    sbt_pair(t, ["testFull"], ["testFull"], SA, SB, serial=True)


@case
def sbt_same_folder(t):
    sbt_pair(t, ["testFull"], ["testFull"], SA, SA)


@case
def sbt_same_folder_compile_beside_test(t):
    sbt_pair(t, ["testFull"], ["compile"], SA, SA, delay=0.5, count=False)


@case
def sbt_same_folder_no_server_yet(t):
    """the same folder twice when no sbt server runs yet"""
    sbt_ready()
    for _ in range(ROUNDS):
        sbt_bye()
        a, b = Run(S + ["testFull"], SA), Run(S + ["testFull"], SA)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        if a.code or b.code:
            t.d.setdefault("failed_rounds", []).append([[r.code, round(r.secs, 1), clean_text(r.out)[-900:]] for r in (a, b)])
        t.counts["exit_0_but_tests_missing"] += (a.code == 0 and not sbt_tests_ok(a)) + (b.code == 0 and not sbt_tests_ok(b))
        t.nums["servers"].append(len(sbt_servers()))


@case
def sbt_same_folder_no_client(t):
    """--server: a JVM of its own for each run (only the exit codes are looked at)"""
    sbt_ready(); sbt_bye()
    for _ in range(ROUNDS):
        a, b = Run(S + ["--server", "testFull"], SA), Run(S + ["--server", "testFull"], SA)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)


@case
def sbt_publish_local(t):
    """publishLocal of the same version from two folders"""
    sbt_ready()
    for _ in range(ROUNDS):
        a, b = Run(S + ["lib/publishLocal"], SA), Run(S + ["lib/publishLocal"], SB)
        together(a, b)
        t.look(a, b)


@case
def sbt_cached_test_of_the_other_folder(t):
    """a test reads a file sbt doesn't know of; the file is right in one folder and wrong in the other"""
    good, bad = BASE + "/sbt/good", BASE + "/sbt/bad"
    try:
        for i in range(ROUNDS):
            for f, text in ((good, "good"), (bad, "bad")):
                write(f + "/project/build.properties", f"sbt.version={SBT}\n")
                write(f + "/build.sbt", f'name := "data"\nscalaVersion := "{SCALA}"\nlibraryDependencies += "org.scalameta" %% "munit" % "1.1.1" % Test\n')
                write(f + "/data/who.txt", text)
                write(f + "/src/test/scala/DataSuite.scala", f"""class DataSuite extends munit.FunSuite {{
  test("round {i}: the file says good") {{
    assertEquals(scala.io.Source.fromFile(System.getProperty("user.dir") + "/data/who.txt").mkString, "good")
  }}
}}
""")
            a = alone(S + ["test"], good, check=False)
            b = alone(S + ["test"], bad, check=False)
            c = alone(S + ["testFull"], bad, check=False)
            t.counts["good_folder_passes"] += a.code == 0
            t.counts["bad_folder_passes_with_test"] += b.code == 0
            t.counts["bad_folder_passes_with_testFull"] += c.code == 0
            if i == 0:
                t.d["bad_folder_test_says"] = clean_text(b.out)[-900:]
                t.d["bad_folder_testFull_says"] = clean_text(c.out)[-900:]
    finally:
        for f in (good, bad):
            alone(S + ["shutdown"], f, check=False)


@case
def sbt_fixed_port(t):
    """a test that opens a fixed port, two folders; the servers are started with the variable"""
    sbt_ready()
    sbt_bye()
    sbt_ports(t)
    sbt_bye()


@case
def sbt_variable_and_running_server(t):
    """the same variable, but the servers run already: does the test see it?"""
    sbt_ready()
    sbt_bye()
    for f in (SA, SB):
        alone(S + ["compile"], f)
    sbt_ports(t)


def sbt_ports(t):
    e = {"TWICE_PORT": str(PORT)}
    for _ in range(ROUNDS):
        c = S + ["app/testOnly PortSuite"]
        a, b = Run(c, SA, e), Run(c, SB, e)
        t.nums["at_once"].append(together(a, b))
        t.look(a, b)
        t.counts["test_did_not_see_the_variable"] += (a.code == 0 and a.secs < 1.5) + (b.code == 0 and b.secs < 1.5)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--rounds", type=int, default=10)
    p.add_argument("--keep", action="store_true")
    p.add_argument("--list", action="store_true")
    p.add_argument("cases", nargs="*")
    o = p.parse_args()
    if o.list or not o.cases:
        for n, f in CASES.items():
            print(f"{n:45} {(f.__doc__ or '').strip()}")
        wipe(HOME); shutil.rmtree(BASE)
        sys.exit()
    ROUNDS = o.rounds
    try:
        for n in o.cases:
            t = Tally(n)
            try:
                CASES[n](t)
                t.done(ROUNDS)
            except (Exception, SystemExit) as e:
                print(json.dumps({"case": n, "stopped": repr(e)[-3000:]}), flush=True)
    finally:
        for f in (GA, KA):
            if os.path.exists(f):
                subprocess.run(["gradle", "--stop"], cwd=f, env=ENV, capture_output=True)
        sbt_bye()
        if o.keep:
            print("kept: " + BASE)
        else:
            time.sleep(2)
            wipe(HOME)
            shutil.rmtree(BASE, ignore_errors=True)
