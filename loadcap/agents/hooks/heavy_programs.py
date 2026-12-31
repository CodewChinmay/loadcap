"""The programs with heavy calls: HEAVY has a rule for each, which says from the arguments whether a call is heavy and what it
usually needs. What starts such a program (wrappers, package scripts) is looked through in heavy_commands.py."""
import json
import os
import re

from shell_line import ASSIGN, Pattern


ALL = "all"         # keeps every core busy: see _half()
GB_PER_WORKER = 0.5 # (both as in loadcap/usual_sizes.py)
_sizes = None
NEVER = {"--help", "-h", "--version", "-version", "help", "--watch", "-w", "--dry-run", "--list", "--list-tests",
         "--collect-only", "--co", "--ui", "--debug"}
# ...except where one of them means something else
NOT_NEVER = dict(
    {n: {"-w"} for n in ("make", "gmake", "ninja", "scons", "npm", "pnpm", "yarn", "bun")},      # (prints folders; a workspace)
    **{n: {"-w", "--debug"} for n in ("gradle", "gradlew", "mvn", "mvnw", "mvnd")},     # (more output, and the same build)
    jest={"-w", "--debug"},                 # (a number of workers; says how it is set up, and then runs the tests)
    cargo={"--debug", "--version"},         # (`cargo install --path . --debug`: another profile; `cargo install NAME --version 1.2`)
    rector={"--dry-run"},                   # (reads all the same files)
    **{n: {"-w"} for n in ("sphinx-build", "sphinx")},      # (a file for the warnings)
    cabal={"-w"}, HandBrakeCLI={"-w"},      # (the compiler; the width)
    next={"--debug"}, tauri={"--debug"}, turbo={"--ui"}, flutter={"--debug"})
# The last field of a hit for a command that may well take only seconds: `loadcap run` starts it at once when
# its last runs did. (Not for builds: one with nothing to do is short, and the next one isn't.)
MAY_BE_SHORT = ("short",)


def _program(word):
    """`node_modules/.bin/vite`, `vite@latest` -> vite. (The program in Blender.app has a capital letter.)"""
    name = re.sub(r"(?<=.)@.*$", "", os.path.basename(word))
    return "blender" if name == "Blender" else name


def never(prog):
    """The words with which no call of this program is heavy."""
    return NEVER - NOT_NEVER.get(prog, set())


def _sub(args, *names):
    """Is the first word that is not an option one of names? (`cargo +nightly --locked build`)"""
    first = next((a for a in args if a[:1] not in ("-", "+")), "")
    return first if first in names else ""


def _after(args, name):
    return args[args.index(name) + 1:]


def _not_values(args, valued):
    return [a for i, a in enumerate(args) if not (i and args[i - 1] in valued)]


def _words(args, valued=()):
    """The words that are no option, and not the value of one of these options."""
    return [a for a in _not_values(args, valued) if a[:1] not in ("-", "+")]


# Names of tasks and targets, in parts (`web:dev`, `serve-docs`): these run until somebody ends them...
ENDLESS = {"start", "dev", "develop", "serve", "server", "preview", "watch", "run", "up", "ui"}
# ...these targets too, or they need the keyboard (`make -j8 menuconfig`, `flash monitor`, `docs-live`)
INTERACTIVE = Pattern(r"(.*[:_.-])?(monitor|logs|tail|shell|console|repl|qemu|psql|notebook|lab|live\w*|runserver|devserver|autobuild|\w*config)$")
# ...these end, and of any other name nobody knows
ENDING = Pattern(r"(build|test|lint|check|type-?check|types|typegen|format|fmt|clean|compile"
                 r"|generate|codegen|e2e|coverage|bundle|package)(?![a-z])")
LIGHT_TARGETS = {"clean", "distclean", "mrproper", "help", "format", "fmt"}


def _endless(name):
    return bool(ENDLESS & set(re.split(r"[:_-]+", name)))


def _behind(args, option):
    """The words behind an option (a pattern) up to the next one: `--target app docs`, `--target=app`."""
    out, on = [], False
    for a in args:
        m = re.match(r"(?:%s)(?:=(.*))?$" % option, a)
        on = bool(m) or (on and a[:1] != "-")
        out.append((m.group(1) or "") if m else a if on else "")
    return [w for w in out if w]


def _light_targets(targets):
    """`make -j8 clean`: seconds. `make -j8 run`: perhaps for ever."""
    return any(_endless(t) or INTERACTIVE.match(t) for t in targets) or (bool(targets) and set(targets) <= LIGHT_TARGETS)


def _table():
    """sizes.json, which `loadcap run` reads too."""
    global _sizes
    if _sizes is None:
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "sizes.json"), encoding="utf-8") as f:
            _sizes = json.load(f)
    return _sizes


def _half():
    """What a command asks for that keeps every core busy (ALL)."""
    return max(4, (os.cpu_count() or 1) // 2)


def _count(prog, args):
    """The number of workers that the command itself gives: N of `-j N`, `-jN`, `--jobs N`, `--jobs=N`, or of a share of the
    cores (`50%`). None: not given. ALL: no number, or one we can't read."""
    if prog in ("pytest", "jest", "playwright") and "--" in args:
        args = args[:args.index("--")]
    if set(_table()["one_worker"].get(prog, ())) & set(args):
        return 1
    options, found, cores = _table()["workers"].get(prog, ()), None, os.cpu_count() or 1
    for i, a in enumerate(args):
        if prog in ("make", "gmake", "scons"):
            a = re.sub(r"^-[a-zA-Z]+j(?=\d*$)", "-j", a)            # (`-kj8`)
        if a in options:
            v = args[i + 1] if i + 1 < len(args) else ""
        elif a.startswith(tuple(o + "=" for o in options)):
            v = a.partition("=")[2]
        else:                               # (`-j8`, `-nauto`, `-j$(nproc)`; not `go test -parallel 4`)
            m = re.match(r"(-\w)((?:\d|\$|auto|logical).*)", a)
            if not m or m.group(1) not in options:
                continue
            v = m.group(2)
        if prog == "pytest" and v in ("auto", "logical"):
            found = ALL
            continue
        share = re.match(r"(\d{1,3})%$", v)
        found = int(v) if v.isdigit() else max(1, cores * int(share.group(1)) // 100) if share else found or ALL
    if prog in ("bazel", "bazelisk", "buck2") and found not in (None, ALL) and found > _half():
        return ALL                          # (`--jobs=200` is for builds on other machines)
    if prog == "pytest" and found:          # (`-n auto --maxprocesses 4`)
        most = re.findall(r" --maxprocesses[ =]([1-9]\d{0,5})(?= )", " %s " % " ".join(args))
        found = min(cores if found == ALL else found, int(most[-1])) if most else found
    if found == cores > 2:
        return ALL                          # (`-j$(nproc)`, which `loadcap run` gets as a number: the same as a bare `-j`)
    if found == 0 and prog == "ctest":
        return ALL                          # (no limit at all since CMake 3.29; for most others 0 is their default, or an error)
    return found or None


def usual(command, workers=None):
    """(cores, GB) from the table that `loadcap run` uses too. workers: the number the command itself gives, or ALL."""
    sizes = _table()["sizes"]
    cpu, ram = sizes.get(command) or sizes.get(command.split()[0]) or (4, 4)
    if workers in (None, ALL):
        return workers or cpu, ram
    return workers, max(ram, min(workers, os.cpu_count() or 1) * GB_PER_WORKER)


def _hit(label, workers=None, short=(), like=None):
    """What a rule in HEAVY says about a heavy command: (label, cores, GB), and MAY_BE_SHORT behind it for some. workers: as in
    usual(). like: the name in the table, if that isn't the label."""
    return (label,) + usual(like or label, workers) + short


def _subcommand(*names, valued=()):
    def rule(prog, args):
        name = _sub(_not_values(args, valued), *names)
        return name and _hit(prog + " " + name, _count(prog, args))
    return rule


def _webpack(prog, args):
    """Also rspack. (`webpack server` is `webpack serve`; the others print something)"""
    other = _sub(args, "serve", "server", "s", "dev", "preview", "watch", "w", "configtest", "t", "info", "i", "init", "version", "v")
    return not other and "-v" not in args and _hit(prog)


def _watches(args):
    return any(re.match(r"-[a-z]?w|--?(watch|serve)|serve$", a) for a in args)      # (`rollup -cw`)


def _rollup(prog, args):
    return any(re.match(r"-c|--config", a) for a in args) and not _watches(args) and _hit(prog)


def _ng(prog, args):
    """`ng test` watches, or doesn't, as the project says."""
    if _sub(args, "test", "t") and not {"--no-watch", "--watch=false"} & set(args) or any(a.startswith("--include") for a in args):
        return None
    name = _sub(args, "build", "b", "test", "t")
    name = {"b": "build", "t": "test"}.get(name, name)
    return name and _hit("ng " + name)


TURBO_VALUED = ("--filter", "-F", "--concurrency", "--cache-dir", "--cwd", "--output-logs", "--log-order", "--log-prefix", "--env-mode",
                "--token", "--team", "--api", "--ui", "--cache-workers", "--remote-cache-timeout")
TYPES = Pattern(r"(type-?check|check[-:]types|types[-:]check)(?![a-z])")        # (`check-types`: as create-turbo writes it)
LERNA_VALUED = ("--scope", "--ignore", "--concurrency", "--since", "--exclude-dependents", "--npm-client", "--loglevel")


def _monorepo(prog, args):
    """Heavy when it builds, tests or checks types (a `tsc` for each package, many at once), and every task that it is asked for
    surely ends (`turbo run build dev` does not)."""
    if any(re.match(r"--(dry|dry-run|graph)(=|$)", a) for a in args):
        return None                         # (says what it would do)
    if prog == "nx" and any(re.match(r"--test(File|-file|NamePattern)|[^-].*\.(spec|test)\.[cm]?[jt]sx?$", a) for a in args):
        return None                         # (`nx test web --testFile=a.spec.ts`)
    words = _words(args, {"turbo": TURBO_VALUED, "lerna": LERNA_VALUED}.get(prog, ()))
    many = prog == "nx" and _sub(args, "run-many", "affected")
    if many:
        tasks = [t for given in _behind(args, "-t|--targets?") for t in given.split(",") if t]
    elif prog == "nx":                      # `nx build web`, `nx run web:build:production`
        tasks = words[1:2] and words[1].split(":")[1:2] if words[:1] == ["run"] else words[:1]
    elif prog == "lerna":                   # `lerna run build,test`
        tasks = words[1].split(",") if words[:1] == ["run"] and len(words) > 1 else []
    else:
        tasks = [t.split("#")[-1] for t in (words[1:] if words[:1] == ["run"] else words) if t not in ("true", "false")]      # (`--summarize true`)
    if not all(ENDING.match(t) and not _endless(t) for t in tasks) or (tasks and set(tasks) <= LIGHT_TARGETS):
        return None                         # (`nx run-many -t clean`: seconds, as with make)
    name = many or next((n for n in (ENDING.match(t).group(1) for t in tasks) if n in ("build", "test")), "")
    types = not name and any(TYPES.match(t) for t in tasks)
    name = "typecheck" if types else name
    return name and _hit(prog + " " + name, like="lerna run" if prog == "lerna" else prog + " build" if types else None)


def _cargo(prog, args):
    args = _not_values(args, ("--config", "--color", "-Z", "-C"))
    if "--version" in args and not _sub(args, "install"):
        return None
    n = _count(prog, args)
    if _sub(args, "nextest"):               # (its -j is the number of tests at once: the build before them uses every core)
        return _sub(_after(args, "nextest"), "run", "r") and _hit("cargo nextest")
    if _sub(args, "tauri"):
        return _sub(_after(args, "tauri"), "build") and _hit("cargo tauri build")
    name = _sub(args, "build", "b", "test", "t", "bench", "check", "c", "clippy", "doc", "d", "install", "fix", "rustc", "rustdoc", "llvm-cov", "miri")
    if (name == "llvm-cov" and {"run", "report", "clean", "show-env"} & set(args)) or (
            name == "miri" and not _sub(_after(args, "miri"), "test", "nextest")):
        return None
    return name and _hit("cargo " + {"b": "build", "t": "test", "c": "check", "d": "doc"}.get(name, name), n)


def _go(prog, args):
    args = _not_values(args, ("-C",))
    name = _sub(args, "build", "install", "test", "vet")
    if any(re.match(r"--?fuzz(=|$)", a) for a in args) and not any(re.match(r"--?fuzztime(=|$)", a) for a in args):
        return None                         # (it goes on for ever)
    options = args[:args.index("-args")] if name == "test" and "-args" in args else args
    # (`$(go list ./... | grep -v e2e)`, as many Makefiles say it)
    many = any(a.endswith("...") or re.match(r"\$\(go list [^)]*\.\.\.", a) for a in args)
    return name and many and _hit("go " + name, _count(prog, options), MAY_BE_SHORT if name == "vet" else ())


def _gotestsum(prog, args):
    """`go test` with another output: every package when none is named, also behind a `--`."""
    if _sub(args, "tool") or any(re.match(r"--(watch|raw-command)", a) for a in args):
        return None
    words = _words(args, ("-f", "--format", "--junitfile", "--jsonfile", "--packages"))
    return (not words or any(w.endswith("...") for w in words)) and _go("go", ["test", "./..."] + args) and _hit(prog)


def _golangci(prog, args):
    return _sub(args, "run") and not any(a.endswith(".go") for a in args) and _hit(prog, _count(prog, args), MAY_BE_SHORT)


def _swift(prog, args):
    name = _sub(args, "build", "test")
    if any(re.match(r"--(show-.*path|print-manifest-job-graph)$|-l$", a) for a in args) or (
            name == "test" and _sub(_after(args, "test"), "list", "last")):
        return None
    return name and _hit("swift " + name, _count(prog, args))


XCODE_SAYS = Pattern(r"-(list|usage|help|license|showsdks|show(BuildSettings|BuildSettingsForIndex|destinations|TestPlans|Component)|find-\w+|"
                     r"enumerate-tests|checkFirstLaunchStatus|runFirstLaunch|(download|import|delete)[A-Z]\w*|prepareDeviceSupport|"
                     r"resolvePackageDependencies)$")
XCODE_VALUED = ("-derivedDataPath", "-exportPath", "-archivePath", "-exportOptionsPlist", "-scheme", "-target", "-project", "-workspace",
                "-configuration", "-sdk", "-destination", "-resultBundlePath", "-testPlan", "-xcconfig", "-toolchain", "-arch", "-jobs")


def _xcodebuild(prog, args):
    actions = ("build", "test", "archive", "analyze", "build-for-testing", "test-without-building", "docbuild", "install")
    words = _not_values(args, XCODE_VALUED)         # (`-derivedDataPath build clean` is no build)
    name = next((a for a in words if a in actions), "")
    if any(XCODE_SAYS.match(a) for a in words) or (not name and any(a == "clean" or a.startswith(("-export", "-create")) for a in words)):
        return None
    return _hit(("xcodebuild " + name).strip(), _count(prog, args), like="xcodebuild")


def _dotnet(prog, args):
    """Also `dotnet msbuild` and `msbuild`. `-t:Run` starts the program, `-t:Clean` takes a moment, `-getProperty:X` only says something."""
    name = "" if prog == "msbuild" else _sub(args, "build", "test", "publish", "pack", "msbuild")
    targets = [t.lower() for a in args for m in [re.match(r"(?:--?|/)(?:t|target):(.+)", a, re.I)] if m for t in re.split("[;,]", m.group(1))]
    if not name and prog != "msbuild" or "run" in targets or (targets and set(targets) == {"clean"}):
        return None
    if any(re.match(r"(--?|/)(\?|h|help|ver|version|targets|ts|(pp|preprocess)(:.*)?)$", a, re.I) or (
            re.match(r"--?get(Property|Item):", a, re.I) and not targets) for a in args):
        return None
    if (name == "test" and {"-t", "-lt"} & set(args)) or (name == "pack" and "--no-build" in args):
        return None
    return _hit((prog + " " + name).strip())


GRADLE_TASK = Pattern(r"(?:.*:)?((assemble|build|bundle|check|compile|connected|install|link|lint|package|test)(?!Environment)\w*|(?!clean)(\w+Tests?|\w*[jJwW]ar|nativeCompile"
                      r"|\w+(Webpack|Distribution)|publish\w*ToMavenLocal))$")          # (link, Webpack, Distribution: Kotlin Multiplatform)
GRADLE_RUNS = Pattern(r"(?:.*:)?(run\w*|\w+Run|\w*Serve|\w+Up|start\w*|quarkusDev)$")       # an application, which may be a server
GRADLE_VALUED = ("-x", "--exclude-task", "--tests", "-p", "--project-dir", "-b", "--build-file", "-c", "--settings-file", "-I",
                 "--init-script", "-g", "--configuration", "--dependency", "--property", "--project-name", "--max-workers")


def _gradle(prog, args):
    tasks = _words(args, GRADLE_VALUED)
    task = next((a for a in tasks if GRADLE_TASK.match(a)), "")
    if any(GRADLE_RUNS.match(a) or _endless(a.split(":")[-1]) for a in tasks) or any(
            re.match(r"-[iqsdw]*t$|--continuous$|-m$|--debug-jvm$", a) for a in args):
        return None                         # (--debug-jvm: the tests wait for a debugger)
    return task and _hit("gradle " + task.split(":")[-1], _count(prog, args), like="gradle")


MAVEN_VALUED = ("-pl", "--projects", "-f", "--file", "-P", "--activate-profiles", "-s", "--settings", "-gs", "-t", "-rf", "--resume-from", "-T",
                "--threads", "-l", "--log-file", "-D", "--define")
# `package spring-boot:run@web`, `exec:java`, `jetty:run-war`: a program, a watcher or a console
MAVEN_RUNS = Pattern(r".*:(run|exec|java|dev|start|watch|console|cc|codeserver|serve)[\w-]*(@.*)?$")


def _maven(prog, args):
    goals = _words(args, MAVEN_VALUED)
    goal = next((a for a in goals if a in ("compile", "test-compile", "test", "package", "integration-test", "verify", "install", "deploy",
                                      "native:compile", "native:compile-no-fork")), "")
    if any(MAVEN_RUNS.match(a) for a in goals) or any(re.match(r"-Dmaven\.(surefire|failsafe)\.debug(?!=false)", a) for a in args):
        return None
    return goal and _hit("mvn " + goal, _count(prog, args), like=prog)


SBT_ENDS = Pattern(r"(?:[\w-]+[/:])*(clean|update|reload|compile|test|testFull|assembly|package|publishLocal|scalafmt\w*|coverage\w*)$")
SBT_VALUED = ("-mem", "--mem", "-java-home", "--java-home", "-sbt-version", "--sbt-version")


def _sbt(prog, args):
    """Only words that are known to end: without one, sbt is a console."""
    words = [w.strip() for a in _not_values(args, SBT_VALUED) if a[:1] != "-" for w in a.split(";")]        # (`sbt "clean; test"`)
    words = [re.sub(r"^(\+\+\s*\S+|\+|(project|set) .*)\s*", "", w) for w in words]       # (`+test`, `++2.13.16 test`: other versions of Scala)
    words = [re.sub(r"\s*([/:])\s*", r"\1", w) for w in words if w]         # (`core / test`)
    heavy_one = [w for w in words if re.search(r"(compile|test|testFull|assembly|package|publishLocal)$", w)]
    return heavy_one and all(SBT_ENDS.match(w) for w in words) and _hit("sbt " + re.split("[/:]", heavy_one[0])[-1], like="sbt")


def _make(prog, args):
    n = _count(prog, args)
    if n is None or (n != ALL and n <= 2) or {"-n", "--just-print", "--recon", "-q", "--question"} & set(args):
        return None
    targets = [a for a in _words(args, ("-C", "--directory", "-f", "--file", "--makefile", "-I", "-l", "-o", "-W"))
               if not a.isdigit() and a[:1] != "$" and not ASSIGN.match(a)]        # (`-j 8`, `-j $(nproc)`, `CC=clang`)
    return not _light_targets(targets) and _hit(prog + " -j", n, like=prog)


def _sphinx(prog, args):
    """Also `python -m sphinx`. Without -j it uses one core."""
    n = _count(prog, args)
    return n is not None and (n == ALL or n > 2) and _hit(prog + " -j", n, like=prog)


SCONS_LIGHT = {"-c", "--clean", "--remove", "-n", "--no-exec", "--just-print", "--recon", "-q", "--question", "-H", "--help-options", "-v",
               "--interact", "--interactive"}


def _scons(prog, args):
    """As make: one step at a time without -j. (`platform=macos` is no target.)"""
    n = _count(prog, args)
    targets = [a for a in _words(args, ("-C", "--directory", "-f", "--file", "--sconstruct", "-j", "--jobs")) if not ASSIGN.match(a)]
    if n is None or (n != ALL and n <= 2) or SCONS_LIGHT & set(args) or _light_targets(targets):
        return None
    return _hit(prog + " -j", n, like=prog)


def _ninja(prog, args):
    if "-n" in args or any(a.startswith("-t") for a in args) or _light_targets(_words(args, ("-C", "-f", "-j", "-k", "-l", "-d", "-w"))):
        return None
    return _hit("ninja", _count(prog, args))


def _cmake(prog, args):
    if "--list-presets" in args or args[:1] not in (["--build"], ["--workflow"]):
        return None
    return not _light_targets(_behind(args, "-t|--target")) and _hit("cmake " + args[0], _count(prog, args), like="cmake")


CTEST_SOME = Pattern(r"-([RLNITDSM]|FA)$|-N|--(tests-regex|label-regex|tests-information|show-only|rerun-failed|dashboard|build-and-test|script|"
                     r"test-model|test-action|print-labels)")


def _ctest(prog, args):
    n = _count(prog, args)
    some = any(CTEST_SOME.match(a) for a in args)
    return not some and n is not None and (n == ALL or n > 2) and _hit("ctest -j", n, MAY_BE_SHORT, like="ctest")


def _meson(prog, args):
    name = _sub(args, "compile", "test")
    words = _words(args, ("-C", "-j", "--jobs", "--num-processes", "-t", "--timeout-multiplier"))[1:]
    if name == "test" and (words or any(re.match(r"--(suite|list|benchmark|gdb|interactive)|-i$", a) for a in args)) or _light_targets(words):
        return None
    n = _count(prog, args)
    return name and "--clean" not in args and not (name == "compile" and n in (1, 2)) and _hit("meson " + name, n)


def _whole(args, some, valued, everything=()):
    """Does a test runner get no file, folder or name to choose by? Then it runs everything. some: the options that choose, or
    do something else; valued: those with a value in the next word; everything: words that stand for the whole suite. An
    option that isn't known here and has a value looks like a file: left alone."""
    i = 0
    while i < len(args):
        a, value = args[i], args[i + 1:i + 2]
        if some.match(a) or (a[:1] != "-" and re.sub(r"^\./(?=.)|/$", "", a) not in everything):
            return False
        i += 2 if a in valued and value and value[0][:1] != "-" else 1
    return True


PYTEST_SOME = Pattern(r"-[xqvsl]*[km]|-[xqvsl]*f$|-V+$|--(lf|last-failed|sw|stepwise|deselect|pdb|trace|fixtures|markers|setup-only|setup-plan|"
                      r"cache-show|pyargs|looponfail)\b")
PYTEST_VALUED = {"-n", "--numprocesses", "--maxprocesses", "--dist", "-c", "--config-file", "--rootdir", "-p", "-o", "--override-ini", "-W", "-r", "--tb",
                 "--cov", "--cov-report", "--cov-config", "--durations", "--maxfail", "--timeout", "--junitxml", "--junit-xml", "--ignore",
                 "--log-level", "--log-cli-level", "--color", "--import-mode", "--cov-fail-under", "--ds", "--ignore-glob", "--timeout-method",
                 "--durations-min"}
# With workers a folder or a marker (`-n auto -m "not slow"`) is usually still a lot of tests; a file or a name is not.
PYTEST_FEW = Pattern(r"-[xqvsl]*k|-[xqvsl]*f$|-V+$|--(lf|last-failed|sw|stepwise|pdb|trace|fixtures|markers|setup-only|"
                     r"setup-plan|cache-show|looponfail)\b|[^-].*(\.py$|::)")
# `-m "not slow"` leaves some tests out and runs the rest: nearly everything
PYTEST_BUT = Pattern(r"not \w+( and not \w+)*$")
VITEST_SOME = Pattern(r"-t|-v$|--(testNamePattern|changed|related|dir|mergeReports|standalone|inspect|lastFailed|sinceLastRun|"
                      r"tagsFilter|listTags|clearCache)")
VITEST_VALUED = {"-c", "--config", "-r", "--root", "--reporter", "--outputFile", "--environment", "--pool", "--maxWorkers", "--mode",
                 "--testTimeout", "--hookTimeout", "--retry", "--bail", "--shard", "--exclude", "--coverage.reporter", "--coverage.provider",
                 "-p", "--project",         # (as in "vitest --project unit*", often all there is but the browser tests. A quick one starts at once)
                 "--coverage.reportsDirectory", "--maxConcurrency", "--sequence.seed"}
JEST_SOME = Pattern(r"-[tof]|--(testNamePattern|testPathPatterns?|onlyChanged|onlyFailures|findRelatedTests|runTestsByPath|"
                    r"changedSince|lastCommit|selectProjects|listTests|collectTests|showConfig|init|clearCache)\b")
JEST_VALUED = {"-c", "--config", "-w", "--maxWorkers", "--rootDir", "--env", "--testEnvironment", "--testTimeout", "--reporters", "--shard",
               "--coverageDirectory", "--coverageReporters", "--outputFile", "--collectCoverageFrom", "--testPathIgnorePatterns"}
PLAYWRIGHT_SOME = Pattern(r"-(g|gv)\b|--(grep|grep-invert|last-failed|only-changed|test-list|debug|ui)\b")
PLAYWRIGHT_VALUED = {"-c", "--config", "-j", "--workers", "--project", "--reporter", "--retries", "--repeat-each", "--shard", "--timeout",
                     "--global-timeout", "--max-failures", "--output", "--trace", "--browser", "--tsconfig"}
FLUTTER_SOME = Pattern(r"-[nN]$|--(name|plain-name|start-paused|machine|pause-after-load)\b")
FLUTTER_VALUED = {"-j", "--concurrency", "-r", "--reporter", "-t", "--tags", "-x", "--exclude-tags", "--timeout", "--coverage-path",
                  "--flavor", "--platform", "-p", "--total-shards", "--shard-index", "--file-reporter", "--dart-define"}
BUN_SOME = Pattern(r"-t|--(test-name-pattern|only$|todo|hot|changed|inspect|filter|no-run|related)")
BUN_VALUED = {"--timeout", "--rerun-each", "--coverage-reporter", "--coverage-dir", "--reporter", "--reporter-outfile", "--preload", "-r",
              "--max-concurrency", "--seed", "--retry", "--path-ignore-patterns", "--environment", "-c", "--config", "--junit-path"}
TSC_SOME = Pattern(r"-v$|--(init|showconfig|listfilesonly|all|clean|dry|lsp|api)\b")
TSC_VALUED = {"-p", "--project", "--outdir", "--rootdir", "--declarationdir", "--tsbuildinfofile", "-t", "--target", "-m", "--module",
              "--moduleresolution", "--lib", "--jsx", "--types", "--typeroots", "--checkers", "--builders"}
TYPE_CHECKERS = ("tsc", "vue-tsc", "tsgo")


def _spelled(prog, args):
    """The options in the one spelling that the lists here have. TypeScript takes one dash and any case (`-noEmit -Watch`), Jest and
    Vitest take `--max-workers` for `--maxWorkers`."""
    if prog in TYPE_CHECKERS:
        return [re.sub(r"^-(?=[a-z]{2})", "--", a.lower()) if a[:1] == "-" else a for a in args]
    if prog in ("jest", "vitest"):
        return [re.sub(r"(?<=\w)-([a-z])(?=[^=]*(=|$))", lambda m: m.group(1).upper(), a.partition("=")[0]) + "".join(a.partition("=")[1:])
                if a[:2] == "--" and not a.startswith("--no-") else a for a in args]
    return args


def _suite(some, valued, everything=(), command="", short=MAY_BE_SHORT):
    """The rule for a test runner: heavy when it runs everything (some, valued, everything: see _whole). command: the word in
    front of the tests, as in `playwright test`."""
    def rule(prog, args):
        whole = (not command or _sub(args, command)) and _whole(_after(args, command) if command else args, some, valued, everything)
        return whole and _hit((prog + " " + command).strip(), _count(prog, args), short)
    return rule


def _pytest(prog, args):
    args = [re.sub(r"^-[xqvsl]+n", "-n", a) for a in args]       # (`-qn4`, `-qn auto`)
    but = [i for i, a in enumerate(args) if i and args[i - 1] in ("-m", "-k") and PYTEST_BUT.match(a)]
    args = [a for i, a in enumerate(args) if not {i, i + 1} & set(but)]
    n = _count("pytest", args)
    if n in (None, 1):
        return _whole(args, PYTEST_SOME, PYTEST_VALUED, (".", "test", "tests")) and _hit("pytest", n, MAY_BE_SHORT)
    return not any(PYTEST_FEW.match(a) for a in _not_values(args, PYTEST_VALUED)) and _hit("pytest -n", n, like="pytest")


TERMINAL = False        # is the command's stdin one? (a person's shell with loadcap's shims; Gemini CLI, Qwen Code)


def _django(prog, args):
    """`manage.py test --parallel`: a process for every core. (Without it there is one.)"""
    whole = _sub(args, "test") and _whole(_after(args, "test"), re.compile(r"-k|--(tag|pdb|testrunner)\b"), ("--parallel", "--settings", "-v", "--verbosity",
                                                                                       "--exclude-tag", "--pythonpath"))
    n = _count("manage.py", args)
    return whole and n not in (None, 1) and _hit("manage.py test", n)


RSPEC_SOME = Pattern(r"-[eEntPv]|--(example|tag|only-|next-failure|bisect|dry-run|init|pattern)")
RSPEC_VALUED = {"-f", "--format", "-o", "--out", "-r", "--require", "-I", "--seed", "--order", "--failure-exit-code", "--exclude-pattern"}
# parallel_rspec, parallel_test: a process for every core. (`-t rspec` is the type here; `-o "-t slow"` hands a choice on to RSpec)
PARALLEL_SOME = Pattern(r"-[ep]|-[nt]\s|--(pattern|exec|only-group|tag|example|only-failures|next-failure|name)")
PARALLEL_VALUED = {"-n", "-t", "--type", "-o", "--test-options", "-m", "--multiply-processes", "--group-by", "--runtime-log", "--allowed-missing",
                   "--unknown-runtime", "--failure-exit-code", "-s", "--single", "--isolate-n", "--exclude-pattern"}
PARALLEL_TESTS = _suite(PARALLEL_SOME, PARALLEL_VALUED, ("spec", "test"))


PREPARES = {"db:test:prepare", "parallel:prepare"}      # (`bin/rails db:test:prepare test`: so Rails writes it into a new project's CI)


def _rspec(prog, args):
    args = [a for i, a in enumerate(args) if not (a.isdigit() and i and args[i - 1] in ("-p", "--profile"))]
    but = [i for i, a in enumerate(args) if i and args[i - 1] in ("-t", "--tag") and a[:1] == "~"]      # (`--tag ~slow`: nearly all of them)
    args = [a for i, a in enumerate(args) if not {i, i + 1} & set(but)]
    return _whole(args, RSPEC_SOME, RSPEC_VALUED, ("spec",)) and _hit("rspec", short=MAY_BE_SHORT)


def _prepared(args):
    return next((args[i:] for i, a in enumerate(args) if a not in PREPARES), [])


PARALLEL_TASK = Pattern(r"parallel:(spec|test)(\[(\d*)\])?$")        # parallel_tests' Rake tasks; with a pattern (`[4,models]`) only some


def _rails(prog, args):
    args = _prepared(args)
    if PARALLEL_TASK.match(" ".join(args)):
        return _rake(prog, args)
    if args[1:] == ["test:system"]:
        args = args[:1]             # (`test test:system`)
    whole = _sub(args, "test", "t", "test:all", "test:system") and _whole(args[1:], re.compile(r"-[ni]|--(name|include)"), ("-s", "--seed", "-e", "--environment"))
    return whole and _hit("rails test", short=MAY_BE_SHORT)


def _rake(prog, args):
    args = _prepared(args)
    parallel = PARALLEL_TASK.match(" ".join(args))
    if parallel:
        return _hit("%s parallel:%s" % (prog, parallel.group(1)), int(parallel.group(3) or 0) or ALL, MAY_BE_SHORT, like="parallel_rspec")
    return args and set(args) <= {"test", "spec"} and _hit("rake " + args[0], short=MAY_BE_SHORT, like="rspec")


def _php_tests(prog, args):
    """ParaTest, and Pest and Laravel's `artisan test` where they start it. One process without: not here."""
    if prog != "paratest" and not {"--parallel", "-p"} & set(args):
        return None
    if prog == "artisan":
        args = _after(args, "test") if args[:1] == ["test"] else ["no"]
    some = re.compile(r"--(filter|group|testsuite|list-|dirty|retry|bail-on)")
    whole = _whole(args, some, ("-p", "--processes", "-c", "--configuration", "--runner", "--coverage-html", "--coverage-clover"), ("tests",))
    return whole and _hit("artisan test" if prog == "artisan" else prog, _count(prog, args) or ALL, MAY_BE_SHORT)


def _php_checks(prog, args):
    """PHPStan, Psalm and Rector for a project, not for one file."""
    words = _words(args, ("-c", "--configuration", "--config", "--memory-limit", "-a", "--autoload-file", "-l", "--level", "--root"))
    first = {"phpstan": ("analyse", "analyze"), "rector": ("process",)}.get(prog, ())
    if (first and words and words[0] not in first) or any(
            w.endswith(".php") for w in words) or any(re.match(r"-V$|--(pro|init|language-server|debug)\b", a) for a in args):
        return None
    return _hit(prog, _count(prog, args), MAY_BE_SHORT)


MIX_SOME = Pattern(r"-[bn]$|--(stale|failed|only|name-pattern|profile-require|listen-on-stdin|breakpoints)")
MIX_VALUED = {"--max-cases", "--max-requires", "--seed", "--exclude", "--include", "--partitions", "--formatter", "--timeout", "--max-failures",
              "--slowest", "--slowest-modules", "--repeat-until-failure", "--exit-status", "--export-coverage"}


def _mix(prog, args):
    """Also `mix precommit`: new Phoenix projects have it (compile, format, test), and tell agents to run it before they finish."""
    if args[:1] == ["do"]:
        return _mix_do(args[1:])
    name = _sub(args, "compile", "deps.compile", "release", "dialyzer", "precommit", "test")
    if not name or (name == "test" and not _whole(_after(args, name), MIX_SOME, MIX_VALUED)):
        return None
    return _hit("mix " + name, _count("mix", args), MAY_BE_SHORT if name in ("dialyzer", "precommit", "test") else ())


def _mix_do(args):
    """`mix do deps.get + compile + test`, before Elixir 1.14 `mix do deps.get, compile, test`: the last heavy one names it."""
    while args[:1] == ["--app"]:            # (one app of an umbrella project: `mix do --app web test`)
        args = args[2:]
    tasks = [t.split() for t in re.split(r" \+ |, ", " ".join(args))]
    if any(t and (t[0] in ("cmd", "eval") or _endless(t[0].replace(".", "-"))) for t in tasks):
        return None                         # (`mix do compile + phx.server`)
    return next(filter(None, (_mix("mix", t) for t in reversed(tasks) if t)), None)


def _dune(prog, args):
    name = _sub(args, "build", "test", "runtest")
    targets = name and _words(_after(args, name), ("-j", "--profile", "--root", "--display", "--workspace", "-p", "--only-packages"))
    if not name or (targets and (name != "build" or set(targets) <= {"@fmt"})):
        return None                         # (`dune test DIR`: a part)
    return _hit("dune " + name, _count(prog, args))


def _zig(prog, args):
    """Only the steps that every project has: `zig build run` may be a server."""
    if args[:1] != ["build"] or any(re.match(r"-l$|--(list-steps|fetch|fuzz|webui)", a) for a in args):
        return None
    steps = _words(args[1:], ("-p", "--prefix", "--prefix-exe-dir", "--prefix-lib-dir", "--prefix-include-dir", "--summary", "--color", "--seed", "--build-file",
                              "--cache-dir", "--global-cache-dir", "--zig-lib-dir", "--search-prefix", "--sysroot", "--system", "--libc", "--maxrss",
                              "--test-timeout", "--error-style", "--multiline-errors", "--fork"))
    return set(steps) <= {"install", "test"} and _hit("zig build", _count(prog, args))


OLD_VITEST = True       # does it count? (project_file.watches() asks what would be without)


def _old_vitest(cwd):
    """Is the project's Vitest older than 3.2? It waits for changes without a terminal too."""
    while OLD_VITEST and cwd:
        try:
            # (never more than this much, and no waiting: a hostile project may have a link to /dev/zero or a pipe there)
            path = os.path.join(cwd, "node_modules", "vitest", "package.json")
            with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), encoding="utf-8") as f:
                major, minor = json.loads(f.read(100000))["version"].split(".")[:2]
                return (int(major), int(minor)) < (3, 2)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            cwd = os.path.dirname(cwd) if os.path.dirname(cwd) != cwd else None
    return False


def _vitest_watches(args, cwd):
    """In a terminal, Vitest without `run` waits for changes when it is done."""
    once = _words(args, VITEST_VALUED)[:1] in (["run"], ["related"]) or {"--run", "--watch=false", "--no-watch"} & set(args) or os.environ.get("CI")
    return not once and (TERMINAL or _old_vitest(cwd))


def _vitest(prog, args):
    """Without `run` too: where an agent runs commands there is no terminal, and then vitest runs once and ends. (heavy() has
    asked _vitest_watches() before)"""
    if _words(args, VITEST_VALUED)[:1] == ["run"]:      # (also `vitest --testTimeout 8000 run`)
        at = args.index("run")
        args = args[:at] + args[at + 1:]
    return _whole(args, VITEST_SOME, VITEST_VALUED) and _hit("vitest", _count(prog, args), MAY_BE_SHORT)


def _tsc(prog, args):
    projects = {"-b", "--build"} & set(args)        # (then the words are projects, else single files)
    args = [a for a in args if a not in ("true", "false") and not (projects and a == "-v")]         # (`--pretty false`; `-b -v` says more)
    whole = not any(TSC_SOME.match(a) for a in args) if projects else _whole(args, TSC_SOME, TSC_VALUED)
    return whole and _hit(prog, short=MAY_BE_SHORT)


def _svelte_check(prog, args):
    return _hit(prog, short=MAY_BE_SHORT)


def _bun_test(args, prog="bun"):
    """Also `deno test`, with an option more."""
    whole = _whole([a for a in args if a != "--" and not re.match(r"-[A-Z]$|--allow-", a)], BUN_SOME, BUN_VALUED)
    return whole and _hit(prog + " test", _count(prog, args), MAY_BE_SHORT)


def _deno(prog, args):
    return _sub(args, "test") and _bun_test(_after(args, "test"), prog)


def _cypress(prog, args):
    one = any(a in ("-s", "--spec", "--no-exit") or a.startswith("--spec=") for a in args)      # (--no-exit: the browser stays open)
    return _sub(args, "run") and not one and _hit("cypress run", _count(prog, args))


def _flutter(prog, args):
    """Also `dart test`, but not `dart build`."""
    name = _sub(args, "build", "test") if prog == "flutter" else _sub(args, "test")
    whole = name != "test" or _whole(_after(args, "test"), FLUTTER_SOME, FLUTTER_VALUED, ("test",))
    return name and whole and _hit(prog + " " + name, _count(prog, args), MAY_BE_SHORT if prog == "dart" else ())


COMPOSE_VALUED = ("-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory", "--ansi", "--progress",
                  "--parallel")


def _docker(prog, args):
    if {"--check", "--print"} & set(args) or any(a.startswith("--call") and a != "--call=build" for a in args):
        return None                         # (reads the Dockerfile and builds nothing)
    kinds = ["build", "bake"]
    if "--build" in args and {"-d", "--detach", "--wait"} & set(args):
        kinds.append("up")                  # (builds the images, starts the services and ends)
    if prog == "docker-compose":
        name = _sub(_words(args, COMPOSE_VALUED), *kinds)
    else:
        name = _sub(args, "build", "bake", "buildx", "compose", "image", "builder")
    if name in ("buildx", "compose", "image", "builder"):
        kind = _sub(_words(_after(args, name), COMPOSE_VALUED if name == "compose" else ()), *kinds)
        name = kind and name + " " + kind
    return name and _hit(prog + " " + name)


# A camera, a screen, a stream or a loop has no end of its own, unless one of these gives it one
FFMPEG_LIVE = Pattern(r"(rtsps?|rtmps?|udp|srt|rtp|tcp)://|/dev/video|(avfoundation|x11grab|gdigrab|v4l2|dshow|pulse|alsa|kmsgrab|lavfi|decklink|fbdev"
                      r"|oss|jack|android_camera)$")
FFMPEG_ENDS = {"-t", "-to", "-shortest", "-frames:v", "-vframes"}
FFMPEG_QUIET = {"-hide_banner", "-nostdin", "-nostats", "-y", "-n"}
PICTURE = Pattern(r"[^%*]*\.(png|jpe?g|webp|bmp|tiff?|avif)$", re.I)
SOUND = Pattern(r".*\.(mp3|wav|flac|m4a|aac|ogg|opus)$", re.I)
SUBTITLES = Pattern(r".*\.(srt|vtt|ass|ssa)$", re.I)


def ffmpeg_light(args):
    """Does this call encode no video? It takes seconds, or one core. (`loadcap run` asks this as well: usual_sizes.py)"""
    args = [a for a in args if a not in FFMPEG_QUIET]
    pairs = list(zip(args, args[1:]))
    if "-i" not in args or args[-2:-1] == ["-i"]:
        return True                         # (`-i x` alone: what is in this file)
    inputs = [v for o, v in pairs if o == "-i"]
    codecs = [v for o, v in pairs if re.match(r"-(c|codec)(:v.*)?$|-vcodec$", o)]
    if codecs[-1:] == ["copy"] or "-vn" in args or SOUND.match(args[-1]) or SUBTITLES.match(args[-1]):
        return True                         # another container, only the sound or subtitles
    if args[-1] in ("-", "/dev/null", "NUL") and all(map(SOUND.match, inputs)):
        return True                         # (how loud is this sound file?)
    return any(o in ("-frames", "-frames:v", "-vframes") and v == "1" for o, v in pairs) or all(
        PICTURE.match(f) for f in inputs + args[-1:])       # one picture


def _ffmpeg(prog, args):
    if ffmpeg_light(args) or {"-re", "-readrate", "-listen"} & set(args):
        return None                         # (-re: at the speed of playing, for a stream)
    live = any(FFMPEG_LIVE.match(a) for a in args) or {("-stream_loop", "-1"), ("-loop", "1")} & set(zip(args, args[1:]))
    ends = FFMPEG_ENDS & set(args) or ("lavfi" in args and any("duration=" in a for a in args))
    return not (live and not ends) and _hit(prog, _count(prog, args))


def _handbrake(prog, args):
    names = {a.partition("=")[0] for a in args}
    if not (names & {"-i", "--input"} and names & {"-o", "--output"}) or "--scan" in names or ("-t", "0") in zip(args, args[1:]):
        return None
    return _hit(prog)


def _blender(prog, args):
    return {"-b", "--background"} & set(args) and "--python-console" not in args and _hit("blender render", _count(prog, args), like="blender")


BAZEL = _subcommand("build", "test", "coverage", valued=("--output_base", "--output_user_root", "--bazelrc", "--host_jvm_args", "--isolation-dir"))
HEAVY = {
    "next": _subcommand("build"), "vite": _subcommand("build"),
    "nuxt": _subcommand("build", "generate"), "nuxi": _subcommand("build", "generate"),
    "astro": _subcommand("build"), "gatsby": _subcommand("build"),
    "docusaurus": _subcommand("build"), "storybook": _subcommand("build"), "vitepress": _subcommand("build"),
    "ng": _ng, "webpack": _webpack, "webpack-cli": _webpack, "rspack": _webpack, "rsbuild": _subcommand("build"), "rollup": _rollup,
    "parcel": _subcommand("build"), "react-router": _subcommand("build"), "remix": _subcommand("build", "vite:build"),
    "react-scripts": _subcommand("build"), "expo": _subcommand("export"), "tauri": _subcommand("build"), "turbo": _monorepo, "nx": _monorepo, "lerna": _monorepo,
    "playwright": _suite(PLAYWRIGHT_SOME, PLAYWRIGHT_VALUED, command="test", short=()), "cypress": _cypress,
    "cargo": _cargo, "go": _go, "gotestsum": _gotestsum, "golangci-lint": _golangci, "swift": _swift, "xcodebuild": _xcodebuild,
    "gradle": _gradle, "gradlew": _gradle, "mvn": _maven, "mvnw": _maven, "mvnd": _maven, "sbt": _sbt,
    "dotnet": _dotnet, "msbuild": _dotnet, "flutter": _flutter, "dart": _flutter,
    "make": _make, "gmake": _make, "scons": _scons, "ninja": _ninja, "cmake": _cmake,
    "ctest": _ctest, "meson": _meson, "sphinx-build": _sphinx, "sphinx": _sphinx,
    "bazel": BAZEL, "bazelisk": BAZEL, "buck2": BAZEL,
    "pytest": _pytest, "py.test": _pytest, "vitest": _vitest, "jest": _suite(JEST_SOME, JEST_VALUED),
    "tsc": _tsc, "vue-tsc": _tsc, "tsgo": _tsc, "svelte-check": _svelte_check, "deno": _deno,
    "manage.py": _django, "django-admin": _django, "maturin": _subcommand("build", "develop"),
    "rspec": _rspec, "parallel_rspec": PARALLEL_TESTS, "parallel_test": PARALLEL_TESTS, "rails": _rails, "rake": _rake, "paratest": _php_tests, "pest": _php_tests, "artisan": _php_tests,
    "phpstan": _php_checks, "psalm": _php_checks, "rector": _php_checks,
    "mix": _mix, "dune": _dune, "zig": _zig,
    "docker": _docker, "podman": _docker, "docker-compose": _docker,
    "ffmpeg": _ffmpeg, "HandBrakeCLI": _handbrake, "remotion": _subcommand("render"), "blender": _blender,
}

# For these the words behind `--` are files to test, and not options of another program.
# (cmake: `cmake --build out -- -j4`. Not Vitest: it ignores them)
FILES_BEHIND = {"pytest", "py.test", "rspec", "jest", "playwright", "cmake", "nx", "gotestsum"}
