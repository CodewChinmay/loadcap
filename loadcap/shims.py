"""`loadcap shims add cargo`: a small program called cargo in <loadcap home>/shims, for agents without a hook, scripts and people.

With that folder first in PATH, a heavy `cargo build` waits for its turn without anybody writing `loadcap run`. The program is
shim.sh with the blanks filled in: it decides about light calls itself and asks agents/hooks/shim.py about the others. Nothing
outside the folder is changed: the line for PATH is printed, and the user puts it where it should count.
"""
import os
import shlex
import shutil
import sys

import psutil

from . import service, system

HERE = os.path.dirname(os.path.abspath(__file__))
HOOKS = os.path.join(HERE, "agents", "hooks")
SCRIPT = os.path.join(HOOKS, "shim.py")
MARK = ".loadcap-shims"             # a file that says: these are shims, look for the program behind this folder
OURS = "# loadcap shim for "        # how the second line of each begins
# Program -> the words without which no call of it is heavy (heavy_programs.py: HEAVY), as patterns of the shell. "*": any call may be.
WORDS = {
    "cargo": "build | b | test | t | bench | check | c | clippy | doc | d | install | nextest | fix | rustc | rustdoc | llvm-cov | miri | tauri",
    "go": "*...", "golangci-lint": "run", "gotestsum": "*", "ctest": "-j* | --parallel*", "meson": "compile | test", "swift": "build | test", "dotnet": "build | test | publish | pack | msbuild", "flutter": "build | test",
    "dart": "test", "fvm": "flutter | dart",
    "xcodebuild": "*", "ninja": "*", "cmake": "--build | --workflow", "make": "-*j* | --jobs*", "gmake": "-*j* | --jobs*", "scons": "-*j* | --jobs*",
    "gradle": "*assemble* | *build* | *bundle* | *check* | *compile* | *connected* | *install* | *lint* | *package* | *test* | *Test* | *[jJ]ar | *[wW]ar | *nativeCompile | *link* | *Webpack | *Distribution | *ToMavenLocal",
    "mvn": "compile | test-compile | test | package | integration-test | verify | install | deploy | native:compile*",
    "mvnd": "compile | test-compile | test | package | integration-test | verify | install | deploy | native:compile*",
    "sbt": "*compile* | *test* | *assembly* | *package* | *publishLocal*",
    "bazel": "build | test | coverage", "bazelisk": "build | test | coverage", "buck2": "build | test", "pytest": "*", "uv": "run", "uvx": "*", "coverage": "run", "maturin": "build | develop",
    "bundle": "exec", "rspec": "*", "rails": "test | t | test:all | test:system | parallel:*", "rake": "test | spec | parallel:*", "php": "*vendor/bin/* | artisan",
    "mix": "compile | deps.compile | release | dialyzer | precommit | test | do", "dune": "build | test | runtest", "zig": "build",
    "docker": "build | bake | --build", "podman": "build | bake | --build", "docker-compose": "build | --build",
    "ffmpeg": "-i", "HandBrakeCLI": "-i | --input*", "blender": "-b | --background",
    "npm": "run | run-script | test | t | exec | x", "bun": "*", "npx": "*", "pnpm": "*", "yarn": "*",
}
# `cmake -G Ninja` only configures, and calls `ninja cmTC_1a2b3` for each of its small checks of the compiler
LIGHT = {"ninja": ["cmTC_*"]}
BY_PATH = {"gradlew": "gradle", "mvnw": "mvn"}      # started as ./gradlew: PATH has no say
IN_PROJECT = ("next", "vite", "nuxt", "nuxi", "astro", "gatsby", "docusaurus", "storybook", "vitepress", "ng", "webpack", "turbo", "nx", "playwright", "cypress",
              "vitest", "jest", "tsc")


def folder():
    return os.path.join(service.home(), "shims")


def _never(name):
    sys.path.insert(0, HOOKS)
    import pre_tool_use
    sys.path.remove(HOOKS)
    return " | ".join(sorted(pre_tool_use.never(name)) + LIGHT.get(name, []))


def text(name):
    """The program as this installation writes it."""
    with open(os.path.join(HERE, "shim.sh"), encoding="utf-8") as f:
        t = f.read()
    for blank, value in (("ALWAYS", "1" if WORDS[name] == "*" else ""), ("NEVER", _never(name)), ("WORDS", WORDS[name]), ("NAME", name),
                         ("PYTHON", shlex.quote(service.stable_path(sys.executable))),
                         ("SCRIPT", shlex.quote(service.stable_path(SCRIPT)))):
        t = t.replace("@%s@" % blank, value)
    return t


def _read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def _is_ours(path):
    return not os.path.islink(path) and OURS in "".join(_read(path).splitlines(True)[1:2])


def there():
    """The names of the shims that are there."""
    try:
        return sorted(n for n in os.listdir(folder()) if not n.startswith(".") and _is_ours(os.path.join(folder(), n)))
    except OSError:
        return []


def _first(name):
    """(what `name` starts with this PATH, the real program behind the shims), each a path or None."""
    dirs = os.environ.get("PATH", "").split(os.pathsep)
    real = os.pathsep.join(d for d in dirs if not os.path.exists(os.path.join(d, MARK)))
    return shutil.which(name), shutil.which(name, path=real) if real else None


def _problem(name):
    """Why there can't be a shim with this name, or None."""
    if name in BY_PATH:
        return "%s is started by its path (./%s), so a shim would never be used: write `loadcap run -- ./%s build`" % (name, name, name)
    if name in IN_PROJECT:
        return "%s usually comes from the project's node_modules, which goes before the shims: add npm, npx, pnpm or yarn" % name
    if name not in WORDS:
        return "loadcap doesn't know which calls of %s are heavy. It knows: %s" % (name, " ".join(sorted(WORDS)))
    if not _first(name)[1]:
        return "there is no %s in PATH here, and a shim would make other programs believe that there is" % name
    path = os.path.join(folder(), name)
    if os.path.lexists(path) and not _is_ours(path):
        return "%s is there already and is not loadcap's" % path
    return None


def _typed_in(*shells):
    """Was this typed in one of these shells? They go on starting a program where they found it last: another one than the shim that
    has come before it, and (Bash only) the shim that is gone: "No such file or directory", 127."""
    try:
        return psutil.Process(os.getppid()).name().lstrip("-") in shells
    except psutil.Error:
        return False


def add(names):
    if os.pathsep in folder():
        print("loadcap shims: %s can't be in PATH, because it has a colon in it" % folder(), file=sys.stderr)
        return 1
    names = list(dict.fromkeys(names))
    problems = {n: p for n, p in zip(names, map(_problem, names)) if p}
    if problems:
        print("loadcap shims: not added: %s" % "\n  ".join(problems.values()), file=sys.stderr)
    names = [n for n in names if n not in problems]
    if not names:
        return 1
    new = [n for n in names if n not in there()]
    service.make_home()
    os.makedirs(folder(), exist_ok=True)
    with open(os.path.join(folder(), MARK), "a", encoding="utf-8"):
        pass
    for name in names:
        path = os.path.join(folder(), name)
        system.write_whole(path, text(name), 0o755)         # (a shell may be reading the old one)
        print("%s: added, runs %s" % (name, _first(name)[1]))
    if all(_first(n)[0] == os.path.join(folder(), n) for n in names):
        if new and _typed_in("bash", "zsh"):
            print("If you have used %s in this terminal before: hash -r" % " or ".join(new))
    else:
        print("\n" + how())
    return 1 if problems else 0


def how():
    """The lines for PATH. They are for the user to add: loadcap edits no shell files. (A new terminal on macOS starts a login
    shell, and Bash as one doesn't read ~/.bashrc.)"""
    d, shell = shlex.quote(folder()), os.path.basename(os.environ.get("SHELL", ""))
    line = ("set -gx PATH %s $PATH" if shell == "fish" else "export PATH=%s:\"$PATH\"") % d
    rc = {"fish": "~/.config/fish/config.fish", "zsh": "~/.zshrc",
          "bash": "~/.bash_profile" if sys.platform == "darwin" else "~/.bashrc"}.get(shell, "your shell's startup file")
    return ("They are used where this folder comes first in PATH. Choose one:\n"
            "  one agent:    env PATH=%s:\"$PATH\" gemini\n"
            "  one project:  PATH_add %s        (in its .envrc, with direnv)\n"
            "  everywhere:   %s        (at the end of %s, then open a new terminal)" % (d, d, line, rc))


def remove(names):
    names, have = list(dict.fromkeys(names)), there()
    used = [n for n in names or have if _first(n)[0] == os.path.join(folder(), n)]
    missing = [n for n in names if n not in have]
    if missing:
        print("loadcap shims: there is no shim for %s" % ", ".join(missing), file=sys.stderr)
        return 1
    for name in names or have:
        os.remove(os.path.join(folder(), name))
        print("%s: removed" % name)
    if used and _typed_in("bash"):
        print("If %s is not found in this terminal now: hash -r" % " or ".join(used))
    if there():
        return 0
    try:
        os.remove(os.path.join(folder(), MARK))
        os.rmdir(folder())
    except OSError:
        pass                    # (not there, or something else is in it)
    print("No shims are left. If you added %s to PATH, take that line out too." % folder() if have else "There are no shims.")
    return 0


def lines():
    """[(what is wrong: "" | "elsewhere" | "broken", name, words)] of the shims that are there."""
    out = []
    for name in there():
        path = os.path.join(folder(), name)
        first, real = _first(name)
        if _read(path) != text(name) or not os.access(path, os.X_OK):
            out.append(("broken", name, "from another version of loadcap: loadcap shims add %s" % name))
        elif not real:
            out.append(("broken", name, "there is no %s behind it in PATH any more: loadcap shims remove %s" % (name, name)))
        elif first != path:
            out.append(("elsewhere", name, "not used in this terminal, where %s comes first" % first))
        else:
            out.append(("", name, "used in this terminal, runs %s" % real))
    return out


def show():
    found = lines()
    for _, name, words in found:
        print("%-12s %s" % (name, words))
    if not found:
        print("no shims. `loadcap shims add cargo` makes heavy calls of cargo wait for their turn, whoever starts them. Known:\n  %s"
              % " ".join(sorted(WORDS)))
    elif any(state == "elsewhere" for state, _, _ in found):
        print("\n" + how())
    return 0


def other_agents():
    """The module of `loadcap hook NAME`, which is among the hooks too."""
    sys.path.insert(0, HOOKS)
    import other_agents
    sys.path.remove(HOOKS)
    return other_agents


def left():
    """For `loadcap agents uninstall` and `loadcap uninstall`: a line about the shims that stay, or None."""
    have = there()
    return "The shims for %s are still there: `loadcap shims remove` takes them away." % ", ".join(have) if have else None


def command(args):
    if system.refuse("shims"):
        print("loadcap shims: " + system.refuse("shims"), file=sys.stderr)
        return 1
    if args.action == "add":
        if not args.names:
            print("loadcap shims add: which programs? For example: loadcap shims add cargo make", file=sys.stderr)
            return 2
        return add(args.names)
    return remove(args.names) if args.action == "remove" else show()


def add_parser(sub):
    p = sub.add_parser("shims", help="queue heavy calls of a program, whoever starts it",
                       description="Writes small programs with the names of build tools into a folder. Where that folder is first in "
                                   "PATH, heavy calls such as `cargo build` go through `loadcap run`, and light ones run at once.")
    p.add_argument("action", nargs="?", choices=["add", "remove", "show"], default="show")
    p.add_argument("names", nargs="*", metavar="program", help="for example cargo, make, xcodebuild (remove without a name: all)")
    p.set_defaults(fn=command)
