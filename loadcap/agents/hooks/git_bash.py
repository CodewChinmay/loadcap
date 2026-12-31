"""What is different on Windows for a line that Claude Code runs in Git Bash (its tool Bash), for the hook (pre_tool_use.py).

The line is one for a POSIX shell, so shell_line.py reads it as everywhere. But which program a word starts is another question there:
in one folder Git Bash takes `npm`, a script for sh, and `loadcap run` takes npm.cmd, as Windows does. And Git Bash changes words that
look like a path of its own (`/app` becomes `C:/Program Files/Git/app`), once, when it starts a Windows program. loadcap is such a
program, so for the others behind it nothing changes. For a program of Git Bash itself (env, say) the change would be new.
In doubt: not the same, and the hook leaves the command alone. Standard library only, and little of it."""
import os
import re

BATCH = (".bat", ".cmd")
ITS_OWN = {"env", "nice"}                   # programs of Git Bash that often stand in front, and that Windows doesn't have
# ...and those that it has under the same name as Windows, where they are another program (bash is WSL's)
OTHER = {"bash", "sh", "zsh", "dash", "timeout", "find", "sort"}
# A word that Git Bash hands to a Windows program as it is, and that its own programs take as it is from one (no path from the root,
# no list with colons, no quotes, no `*`)
PLAIN = re.compile(r"[A-Za-z0-9_.+-][A-Za-z0-9_.@+-]*(=[A-Za-z0-9_.@+-]+)?(/[A-Za-z0-9_.@+-]+)*/?\Z")
WHOLE = re.compile(r"[A-Za-z0-9_./:=@+,-]+( +[A-Za-z0-9_./:=@+,-]+)*\Z")        # nothing that cmd.exe reads in its own way
TAKES_APART = re.compile(rb"(?i)%(~[a-z]*)?[1-9]|\bshift\b")        # `%1`: for that cmd.exe divides a line at `=` and `,` too


def folder(path):
    """`/c/Users/me` and `C:/Users/me` as Windows writes them. None: a folder of Git Bash's own, such as /tmp. Relative ones stay."""
    m = re.match(r"(?:/([A-Za-z])|([A-Za-z]):)(?=/|\Z)/*", path)
    if m:
        return (m.group(1) or m.group(2)).upper() + ":\\" + path[m.end():].replace("/", "\\")
    return None if path[:1] == "/" and os.name == "nt" or re.match(r"[A-Za-z]:|//", path) else path


def short(name):
    """`cargo.exe` -> `cargo`: as the list of heavy commands has it."""
    return re.sub(r"(?i)(?<=.)\.(exe|com|bat|cmd)\Z", "", name)


def activated(words, cwd):
    """`source .venv/Scripts/activate`: the folder that this puts in front of the PATH. None: it is something else."""
    if len(words) != 2 or words[0].text not in ("source", ".") or not words[1].static:
        return None
    path = folder(words[1].text)
    if path is None or re.split(r"[/\\]", path)[-1] != "activate" or not (cwd or os.path.isabs(path)):
        return None
    d = os.path.dirname(os.path.join(cwd or "", path))
    return d if os.path.isfile(os.path.join(d, "activate")) and os.path.isfile(os.path.join(d, "python.exe")) else None


def program(name, cwd, first=()):
    """What both Git Bash and `loadcap run` start for a name: "exe", "own" (a program of Git Bash or MSYS2), or the path of a
    batch file, beside which there is the script for sh that Git Bash takes. None: nothing, or two different things."""
    if name in ITS_OWN:
        return "own"
    if "\\" in name or short(name).lower() in OTHER:
        return None
    if "/" in name:
        path = folder(os.path.expanduser(name) if name[:2] == "~/" else name)
        if path is None or not (cwd or os.path.isabs(path)):
            return None
        folders, name = [os.path.join(cwd or "", os.path.dirname(path))], os.path.basename(path)
    else:
        folders = list(first) + [f.strip('"') for f in os.environ.get("PATH", "").split(os.pathsep) if f.strip('"')]
    given = os.path.splitext(name)[1].lower()
    for f in folders:
        if not os.path.isabs(f):
            return None                     # (a relative entry in PATH: seen from where?)
        base = os.path.join(f, name)
        script, there = os.path.isfile(base), [e for e in (".com", ".exe") + BATCH if os.path.isfile(base + e)]
        if script and given in BATCH:
            return "own"                    # (named with its ending, both give it to cmd.exe: only plain words, to be sure)
        if script and given in (".com", ".exe") or not script and there[:1] == [".exe"]:
            return "own" if any(os.path.isfile(os.path.join(f, d + ".dll")) for d in ("msys-2.0", "cygwin1")) else "exe"
        if script or there:
            return base + there[0] if script and there and there[0] in BATCH else None
    return None


def takes(kind, words):
    """Does a program of this kind get these words from `loadcap run` as it does from Git Bash?"""
    if kind == "exe":
        return True
    if not kind or not all(w.static for w in words):
        return False
    if kind != "own" and all(WHOLE.match(w.text) for w in words):
        with open(kind, "rb") as f:
            if not TAKES_APART.search(f.read(100000)):
                return True                 # (npm.cmd, gradlew.bat: they hand on the whole line)
    return all(PLAIN.match(w.text) and (kind == "own" or "=" not in w.text) for w in words)


def call(exe):
    """How a line for Git Bash starts loadcap.exe: without .exe, as on the other systems, so that a permission rule looks the same."""
    exe = exe.replace("\\", "/")
    return exe[:-4] if exe[-4:].lower() == ".exe" and not os.path.exists(exe[:-4]) else exe
