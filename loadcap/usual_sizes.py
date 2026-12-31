"""What well-known commands usually need: the sizes `loadcap run` asks for before it has measured a command itself.

One source for run_sizes.choose(), after what was learned. These sizes are guesses,
so the coordinator cuts them to the machine and to the user's caps (core/learned.py, fit_guess): they are never the
reason that a command is refused.
"""
import collections
import json
import os
import re

from . import run_sizes, run_workers

# The table is a data file because the agents' hook, which can't import loadcap, reads it as well: so both ask for the same.
# A key is the program, or the program and its subcommand (one or two words); the values are cores and GB. Keep it small: it is there
# so that the everyday heavy commands are not squeezed into 2 cores and 2 GB.
SIZES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agents", "sizes.json")
with open(SIZES, encoding="utf-8") as f:
    _table = json.load(f)
COMMAND_DEFAULTS = {tuple(k.split()): tuple(v) for k, v in _table["sizes"].items()}
WORKERS, ONE_WORKER = _table["workers"], _table["one_worker"]       # program -> its options for a number of workers, and for one
ALL = "all"             # the tool keeps every core busy
GB_PER_WORKER = 0.5     # many workers need more than the table says


def all_cores():
    """What a command that uses every core asks for: half of them, at least 4, as when it was measured (core/learned.py)."""
    n = os.cpu_count() or 1
    return float(min(n, max(4, n // 2)))


# Options before the subcommand with a value in the next word (`docker compose -f a.yml build`, `pnpm --filter web build`)
_COMPOSE = ("-f", "--file", "-p", "--project-name", "--profile", "--env-file")
BAZEL = ("--output_base", "--output_user_root", "--bazelrc", "--host_jvm_args", "--isolation-dir")
_VALUED = {"docker": _COMPOSE, "podman": _COMPOSE, "docker-compose": _COMPOSE, "pnpm": ("--filter", "-F", "--dir", "-C"),
           "npm": ("--workspace", "-w", "--prefix", "-C"), "yarn": ("--cwd",),
           "cargo": ("--config", "--color", "-Z", "-C"), "go": ("-C",), "bazel": BAZEL, "bazelisk": BAZEL, "buck2": BAZEL, "meson": ("-C",)}

PROGRAMS = {k[0] for k in COMMAND_DEFAULTS}
# Several tasks at once, or one that is named with its project: `turbo run lint build`, `nx run web:build:production`
_TASKS = {"turbo": re.compile(r"(?:.*#)?(build|test)(?![a-z])"), "nx": re.compile(r"[^:]+:(build|test)(?![a-z])")}


def _started(words):
    """`pnpm --filter web vitest run` -> `vitest run`: pnpm and yarn start a program of the project without `exec` too."""
    if words[0] in ("pnpm", "yarn"):
        at = next((i for i, w in enumerate(words) if i and w[:1] != "-" and words[i - 1] not in _VALUED[words[0]]), 0)
        if at and words[at] in PROGRAMS:
            return words[at:]
    return words


def table_key(words):
    """The key of COMMAND_DEFAULTS that a command matches, the longest one, or None. (The value of an option can take the place of a
    subcommand, as in `make -C dir build`: then the entry for the program alone catches it.)"""
    # CMake selects its build mode with a flag, not a positional subcommand.
    if words[:1] == ["cmake"] and words[1:2] != ["--build"]:
        return None
    subs = [w for before, w in zip(words, words[1:])
            if before not in _VALUED.get(words[0], ()) and w[:1] not in ("-", "+")]       # (`cargo +nightly build`)
    for n in (2, 1, 0):
        key = tuple(words[:1] + subs[:n])
        if key in COMMAND_DEFAULTS:
            return key
    tasks = [_TASKS[words[0]].match(w) for w in words[1:] if w[:1] != "-"] if words and words[0] in _TASKS else []
    return next(((words[0], m.group(1)) for m in tasks if m), None)


def _jobs_from(text):
    """How many workers the value of an option asks for, also as a share of the cores (`50%`), or None: `auto`, `0`, junk."""
    share = re.match(r"(\d{1,3})%$", text)
    if share:
        return max(1, (os.cpu_count() or 1) * int(share.group(1)) // 100)
    try:
        n = float(int(text))
    except (ValueError, OverflowError):
        return None
    return n if n > 0 else None


SERIAL = ("ctest", "manage.py", "pest", "artisan", "sphinx-build", "sphinx")     # one test or page after another, unless told otherwise: then the table doesn't fit
CLUSTERS = ("make", "gmake", "scons", "pytest")          # (`-kj4`, `-qn4`)
STARTERS = ("xargs", "parallel")        # their own options come first: `xargs -P 8 make -j2`


def _every_core(prog, value):
    """Do these workers without a number mean one for every core? (`pytest -n auto`, `mvn -T 1C`, a bare `make -j`, `ctest -j 0`)"""
    return value in ("auto", "logical") or re.match(r"[\d.]+C$", value) or prog == "ctest" and re.match(r"0+$", value) or \
        prog in ("make", "gmake", "cmake", "ctest", "bun", "deno", "manage.py") and not value.isdigit()


def _parallel_jobs(words):
    """The cores a command asks for itself (`pytest -n 4`, `make -kj4`, `jest --maxWorkers=2`), ALL (`make -j`, `pytest -n auto`)
    or None. The last number counts, but pytest can also replace it with auto, logical or zero."""
    prog = words[0]
    flags = WORKERS.get(prog, ())
    if set(ONE_WORKER.get(prog, ())) & set(words[1:]):
        return 1.0
    if prog == "cargo" and "nextest" in words:          # (-j: tests at once. The build before them uses every core, unless --build-jobs says less)
        build, tests = (re.findall(r" (?:%s)[ =]?([1-9]\d{0,5})(?= )" % names, " %s " % " ".join(words))
                        for names in ("--build-jobs", "-j|--jobs|--test-threads"))
        return max(float(build[-1]), float(tests[-1])) if build and tests else None
    jobs = None
    for w, after in zip(words[1:], words[2:] + [""]):
        if w in flags:
            value = after
        elif w.startswith(tuple(f + "=" for f in flags)):
            value = w.partition("=")[2]
        else:
            m = re.match((r"-[a-zA-Z]*?" if prog in CLUSTERS else "-") + r"([a-zA-Z])(\d.*|auto|logical|)$", w)
            if not m or "-" + m.group(1) not in flags:
                continue
            value = m.group(2) or after
        n = _jobs_from(value)
        if n is not None:
            jobs = n
        elif prog == "pytest" and value in ("0", "auto", "logical"):
            jobs = None if value == "0" else ALL
        elif jobs is None and _every_core(prog, value):
            jobs = ALL
        if prog in STARTERS:
            break
    if prog in ("bazel", "bazelisk", "buck2") and jobs not in (None, ALL) and jobs > all_cores():
        return ALL              # (`--jobs=200` is for builds on other machines)
    if prog == "pytest" and jobs is not None:       # (`-n auto --maxprocesses 4`)
        most = re.findall(r" --maxprocesses[ =]([1-9]\d{0,5})(?= )", " %s " % " ".join(words))
        jobs = min((os.cpu_count() or 1) if jobs == ALL else jobs, float(most[-1])) if most else jobs
    if jobs == os.cpu_count() and jobs > 2:
        return ALL              # (`-j$(nproc)`, the same as a bare `-j`)
    return jobs


def _yarn(words):
    """`yarn workspace web build`, `yarn workspaces foreach -Apt run build` -> `yarn build`; `yarn vite build` -> `vite build`."""
    if words[1:2] == ["workspace"]:
        words = words[:1] + words[3:]
    elif words[1:2] == ["workspaces"] and "run" in words:
        words = words[:1] + words[words.index("run"):]
    program = words[2:] if words[1:2] == ["run"] else words[1:]
    return run_sizes.unwrap(program) if table_key(words) is None and program and table_key(program) else words


def usual(cmd, heavy=None, cwd=None):
    """What run_sizes.choose() gets about a command: a list of (sizes, why), the better one first. heavy: project_file.heavy(), which
    also looks into the package.json: `npm run build` needs what its `next build` does.
    cwd: where the command runs, to see what `cmake --build` uses there."""
    out, known = _from_the_table(cmd), heavy and heavy[1] is not None
    argv = run_sizes.unwrap(list(cmd)) if cwd else []
    if argv and run_sizes.program(argv[0]) == "cmake" and _parallel_jobs(["cmake"] + argv[1:]) is None and \
            run_workers.cmake_is_serial(cmd, argv, cwd, os.environ):
        return [(dict(out[0][0], cpu_cores=run_sizes.PLAIN["cpu_cores"]), "usual for cmake with make, one step at a time without -j")]
    if argv and not known and run_sizes.program(argv[0]) == "ffmpeg" and _parallel_jobs(["ffmpeg"] + argv[1:]) is None and _light(argv[1:]):
        return [(run_sizes.PLAIN, "the default for a light ffmpeg call")]      # (`-c copy`, only the sound, one picture)
    if known:
        cpu, ram = heavy[1:3]
        sizes = {"cpu_cores": all_cores() if cpu == ALL else float(cpu), "ram_gb": float(ram)}
        if sizes != dict(collections.ChainMap(*[size for size, _ in out])):       # (else the table says better why)
            out.insert(0, (sizes, "usual for %s" % heavy[0]))
    return out


def _light(args):
    """(The hook leaves more alone than this: a live stream, everything behind `timeout 60`. Those may encode a video.)"""
    from . import project_file          # (it imports this module)
    return project_file.hook_part("heavy_programs").ffmpeg_light(args)


def _from_the_table(cmd):
    argv = run_sizes.unwrap(list(cmd))          # (`uv run pytest`, `npx next build`, `python -m pytest`, ...)
    if not argv:
        return []
    words = _started([run_sizes.program(argv[0])] + argv[1:])
    if words[0] in ("yarn", "pnpm", "bun"):
        words = _yarn(words)
    key, out = table_key(words), []
    # Only the runner's own options set its workers. CMake forwards native build options.
    if words[0] != "cmake" and "--" in words[1:]:
        words = words[:words.index("--", 1)]
    if key == ("go", "test") and "-args" in words:
        words = words[:words.index("-args")]
    jobs = _parallel_jobs(words) if key or words[0] not in ("bun", "deno") else None        # (`deno serve --parallel`)
    if words[0] in SERIAL and jobs is None and not {"--parallel", "-p"} & set(words):
        return []
    if jobs == ALL:
        out.append(({"cpu_cores": all_cores()}, "a worker for every core in the command"))
    elif jobs is not None:
        out.append(({"cpu_cores": jobs}, "%g worker%s in the command" % (jobs, "" if jobs == 1 else "s")))
    if key is not None:
        cpu, ram = COMMAND_DEFAULTS[key]
        if jobs not in (None, ALL):
            ram = max(ram, min(jobs, os.cpu_count() or 1) * GB_PER_WORKER)
        out.append(({"cpu_cores": all_cores() if cpu == ALL else float(cpu), "ram_gb": float(ram)}, "usual for %s" % " ".join(key)))
    return out
