"""Reads a PowerShell command line for the hook (pre_tool_use.py), on Windows.

PowerShell is a language, and this reads only the smallest part of it: plain words, joined by ; | && || and line breaks,
with ordinary redirections. Everything else is Unsure, and then the hook leaves the whole line alone: a command that runs
without the queue is a small loss, one that was changed is not. Standard library only (the hook starts with python -S -E).

Claude Code names the shell of a command (its tools PowerShell and Bash). Codex doesn't: it starts PowerShell unless the model
has asked for cmd or bash, and its hooks are not told. So a line from Codex is changed only when that makes no difference in any of
them: any_shell().
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))      # (`loadcap doctor` loads this file by its path)
from shell_line import UNREADABLE, Unsure, Word, parse as parse_sh  # noqa: E402  (Word.static: here, that the program gets exactly this)
sys.path.pop(0)

# Typographic quotes, dashes and spaces mean the same as the plain ones to PowerShell, inside a string too
LOOKALIKES = re.compile("[\u0085\u00a0\u1680\u180e\u2000-\u200f\u2013-\u2015\u2018-\u201f\u2028-\u202f\u205f\u2060\u3000\ufeff\0-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Drives of PowerShell's own: with them any command can change what a later word means
OWN_DRIVES = re.compile(r"(?i)\b(?:env|alias|function|variable):")
BARE = re.compile(r"[A-Za-z0-9_./\\:=+@%^~*?,-]+")                      # one word, whatever it means to its command
PLAIN = re.compile(r"[A-Za-z0-9_./\\:=+@-]+\Z")                         # ...that means only itself
NAME = re.compile(r"(?:\.{0,2}[\\/]\.?)?[A-Za-z_][A-Za-z0-9_.+\\/:-]*\Z")   # what may stand at the start of a command
STRING = re.compile(r"""'((?:[^']|'')*)'|"((?:[^"$`]|"")*)\"""")
KEYWORDS = {"begin", "break", "catch", "class", "clean", "configuration", "continue", "data", "define", "do", "dynamicparam",
            "else", "elseif", "end", "enum", "exit", "filter", "finally", "for", "foreach", "from", "function", "hidden", "if",
            "in", "inlinescript", "interface", "module", "namespace", "parallel", "param", "process", "public", "private",
            "return", "sequence", "static", "switch", "throw", "trap", "try", "type", "until", "using", "var", "while", "workflow"}
CD = {"cd", "chdir", "sl", "set-location"}
# Commands that change nothing a later command depends on, except files
HARMLESS = CD | {"echo", "write", "write-output", "write-host", "get-childitem", "gci", "ls", "dir", "get-content", "gc", "cat",
                 "get-location", "gl", "pwd", "get-date", "test-path", "select-object", "select", "select-string", "sls",
                 "out-null", "out-string", "out-host", "out-file", "tee-object", "tee", "measure-object", "measure", "sort-object",
                 "sort", "remove-item", "rm", "del", "erase", "rd", "ri", "rmdir", "mkdir", "md", "new-item", "ni", "copy-item",
                 "cp", "copy", "cpi", "start-sleep", "sleep", "clear-host", "cls", "clear"}
# After one of these PATH may differ, also where it is a program with a function of the same name around it
CHANGES_PATH = {"conda", "mamba", "micromamba", "nvm", "fnm", "volta", "refreshenv", "vcvars64", "vcvarsall", "vsdevcmd"}
BATCH = (".bat", ".cmd")
# An argument that cmd.exe, a PowerShell script (npm.ps1) and a program all read as the same text
SAME_FOR_ALL = re.compile(r"(?:\.{1,2}|(?:\.{0,2}/)?[A-Za-z_][A-Za-z0-9_./:-]*|--?[A-Za-z][A-Za-z0-9-]*|[1-9][0-9]{0,8})\Z")


class Command(object):
    """One command: its words, the pipeline it belongs to, what stands before it, where its errors go, and whether && or ||
    follows."""

    def __init__(self, pipeline, after=""):
        self.words, self.pipeline, self.after = [], pipeline, after
        self.redirected = self.to_file = self.chained = False
        self.errors = ""        # "null" (2>$null), "kept" (2>&1, 2>file: PowerShell reads and formats them)

    @property
    def name(self):
        return self.words[0].text.lower() if self.words else ""


def _word(s, i):
    c = s[i]
    if c in "'\"":
        return _string(s, i, i, "")
    m = BARE.match(s, i)
    if not m or c in "@,":
        raise Unsure("character %r" % c)
    text = m.group()
    if s[m.end():m.end() + 1] in ("'", '"'):
        if not re.match(r"--[A-Za-z][A-Za-z0-9-]*=\Z", text):       # only --name="a b"
            raise Unsure("a string inside a word")
        return _string(s, i, m.end(), text)
    if text.startswith("--%"):
        raise Unsure("--%")
    # (After a `--`, which our prefix ends with, PowerShell makes two arguments of -p:x=y)
    return Word(i, m.end(), text, bool(PLAIN.match(text)) and not re.match(r"-[^-].*:", text))


def _string(s, start, i, before):
    m = STRING.match(s, i)
    if not m:
        raise Unsure("a string with an expansion, or without an end")
    text = m.group(1).replace("''", "'") if m.group(1) is not None else m.group(2).replace('""', '"')
    if s[m.end():m.end() + 1] not in ("", " ", "\t", "\r", "\n", ";", "|", "&", ">"):
        raise Unsure("a word that goes on after a string")
    # (Windows PowerShell loses quotes, empty arguments and a last backslash on the way to a program)
    return Word(start, m.end(), before + text, bool(text) and not re.search(r'["\r\n]|\\\Z', text))


def _redirection(s, i, cmd):
    """A redirection at s[i]? -> its end, else None."""
    m = re.compile(r"([1-6*]?)(>>?)(&[12])?").match(s, i)
    if not m:
        return None
    if not cmd.words:
        raise Unsure("a redirection without a command")
    stream, target, end, null = m.group(1) or "1", m.group(3), m.end(), None
    if target:
        if m.group(2) == ">>" or target == "&2" or stream == "1":
            raise Unsure("redirection")
    else:
        end = re.compile(r"[ \t]*").match(s, end).end()
        null = re.compile(r"(?i)\$null(?![\w:.\[(-])").match(s, end)
        if null:
            end = null.end()
        elif end >= len(s):
            raise Unsure("redirection")
        else:
            end = _word(s, end).end
    cmd.redirected = True
    if stream in "1*" and not null:
        cmd.to_file = True
    if stream in "2*":
        cmd.errors = "kept" if target or not null or cmd.errors == "kept" else "null"
    if s[end:end + 1] not in ("", " ", "\t", "\r", "\n", ";", "|", ">"):
        raise Unsure("redirection")
    return end


def parse(s):
    """The commands of a line, in order. Raises Unsure for anything it does not know for certain."""
    if LOOKALIKES.search(s) or OWN_DRIVES.search(s) or len(s) > 4000:
        raise Unsure("character")
    cmds, i, joined = [Command(0)], 0, False        # joined: the last thing was | && ||, which need a command on both sides
    s = s.rstrip(" \t\r\n")
    while i < len(s):
        c, two, cmd = s[i], s[i:i + 2], cmds[-1]
        if c in " \t":
            i += 1
        elif two in ("&&", "||") or c in ";|\r\n":
            line_end = c in ";\r\n"
            if not cmd.words and (joined or not line_end):
                raise Unsure("an operator without a command")
            i += 2 if two in ("&&", "||") else 1
            joined = not line_end
            cmd.chained = two in ("&&", "||")
            if cmd.words:
                cmds.append(Command(cmd.pipeline + (0 if joined and two != "&&" and two != "||" else 1), two if cmd.chained else c))
            elif c in "\r\n":
                cmd.after = c
        else:
            end = _redirection(s, i, cmd)
            if end is None:
                w = _word(s, i)
                if not cmd.words and (s[i] in "'\"" or not NAME.match(w.text) or w.text.lower() in KEYWORDS):
                    raise Unsure("not a plain command")
                cmd.words.append(w)
                end, joined = w.end, False
            i = end
    if joined:
        raise Unsure("an operator without a command")
    return [c for c in cmds if c.words]


# ------------------------------------------------------------------------------------------- which program it is
def program(name, cwd, path=None):
    """What PowerShell starts for this name: "exe", "batch", or "script" (npm.ps1 with an npm.cmd beside it, which is
    what `loadcap run` starts). None: nothing, or loadcap would start something else."""
    exts = [e.lower() for e in (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";")]
    exts = [e for e in exts if e in (".com", ".exe") + BATCH] or [".exe"]
    given = os.path.splitext(name)[1].lower()
    if given == ".ps1":
        return None
    if re.search(r"[\\/:]", name):
        folders = [cwd] if cwd else []          # (os.path.join leaves an absolute name as it is)
        name = name.replace("\\", os.sep)
    else:
        folders = [f.strip('"') for f in (os.environ.get("PATH", "") if path is None else path).split(os.pathsep) if f.strip('"')]
    for f in folders:
        if not os.path.isabs(f):
            return None                         # (a relative entry in PATH: seen from where?)
        base = os.path.join(f, name)
        found = [e for e in ([""] if given in exts else exts) if os.path.isfile(base + e)]
        if given not in exts and os.path.isfile(base + ".ps1"):
            return "script" if found and found[0] in BATCH else None
        if found:
            return "batch" if (found[0] or given) in BATCH else "exe"
    return None


def same_behind_loadcap(kind, args):
    """Does the program get the same arguments from `loadcap run`? args: its words after the name."""
    if kind == "exe":
        return all(w.static for w in args)
    return bool(kind) and all(w.static and SAME_FOR_ALL.match(w.text) for w in args)


def short_name(word):
    """`.\\Gradlew.bat` -> `gradlew`: the name as the list of heavy commands has it."""
    return re.sub(r"(?i)\.(?:exe|com|bat|cmd)\Z", "", re.split(r"[\\/]", word)[-1]).lower()


def changes_nothing(cmd, cwd):
    """May commands follow it that are looked up here and now? (A script can change PATH, aliases, anything.)"""
    return cmd.name in HARMLESS or short_name(cmd.name) not in CHANGES_PATH and program(cmd.words[0].text, cwd) is not None


def quote(s):
    # (PowerShell ends such a text also at a typographic quote, and also takes two of those for one)
    return "'" + re.sub("['\u2018-\u201b]", lambda m: m.group() * 2, s) + "'"


def call(exe):
    """How a line starts this program."""
    return exe if re.match(r"[A-Za-z]:\\[A-Za-z0-9_.\\-]+\Z", exe) else "& " + quote(exe)


def is_seven():
    """Will the agent use PowerShell 7? It takes pwsh.exe if it is there. (In doubt no: 5.1 is the stricter case.)"""
    return any(os.path.isfile(os.path.join(f.strip('"'), "pwsh.exe")) for f in os.environ.get("PATH", "").split(os.pathsep) if f)


def total_gb():
    """The RAM of this machine."""
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_uint32), ("load", ctypes.c_uint32)] + [(n, ctypes.c_uint64) for n in "abcdefg"]
    st = Status()
    st.length = ctypes.sizeof(st)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        raise OSError("GlobalMemoryStatusEx")
    return st.a / 1024.0 ** 3


# ------------------------------------------------------------------------------------------------------ Codex
# A string that PowerShell, cmd and bash end at the same place and read as the same text
PLAIN_STRING = re.compile(r"""'[^'"%^&|<>;`$!]*'|"[^'"%^&|<>;`$!]*\"""")


def any_shell(line, cmds):
    """-> the commands of a PowerShell line that can get a prefix whatever shell runs it. Raises Unsure when bash reads another
    line. (cmd may: `cd web; npm run build` is only a cd with a strange folder there, and stays one.)"""
    rest = PLAIN_STRING.sub("", line)
    if re.search(r"""[^\s=]['"](?=['"])""", line) or "'" in rest or '"' in rest or re.search(r"""\\(?:['";|&<>\s]|\Z)""", line):
        raise Unsure("quoting that differs between shells")
    try:
        posix = [c for c in parse_sh(line) if c.words]
    except UNREADABLE:
        raise Unsure("not a line for bash")
    if [(c.words[0].start, len(c.words)) for c in posix] != [(c.words[0].start, len(c.words)) for c in cmds]:
        raise Unsure("another line for bash")
    out, clear = [], True
    for c in cmds:
        # For cmd `a; b` is one command, a, with more arguments. After `cd a` that is an error, with or without the prefix.
        # (It reads one line only: what follows a line break is not run at all.)
        clear = c.after in ("\r", "\n") or clear and (c.after != ";" or all(x.name in CD for x in cmds[:cmds.index(c)]))
        if clear:
            out.append(c)
    return out


def on_path(exe, folders=()):
    """Does the plain word loadcap start this program, in each of the three shells? folders: where the line is run. cmd looks there first."""
    exts = (os.environ.get("PATHEXT") or ".COM;.EXE;.BAT;.CMD").split(";")
    if any(os.path.isfile(os.path.join(f, "loadcap" + e.lower())) for f in folders for e in exts if e):
        return False
    for f in os.environ.get("PATH", "").split(os.pathsep):
        f = f.strip('"')
        if f and any(os.path.isfile(os.path.join(f, "loadcap" + e)) for e in ("", ".ps1", ".com", ".exe", ".bat", ".cmd")):
            return (os.path.normcase(os.path.realpath(os.path.join(f, "loadcap.exe"))) == os.path.normcase(os.path.realpath(exe)) and
                    not any(os.path.isfile(os.path.join(f, "loadcap" + e)) for e in ("", ".ps1", ".com")))
    return False


TOML = re.compile(r"""[ \t\r]+|\#[^\n]*|(\"{3}(?:\\.|[^\\])*?\"{3}|'{3}.*?'{3}|"(?:\\.|[^"\\\n])*"|'[^'\n]*'|[\w+:-]+|[\[\]{}=,.\n])""", re.S)


def toml_settings(text):
    """{("windows", "sandbox"): "elevated"}: the single values in a config.toml, however they are written, as text. What stands in
    a list is left out. (Python has a parser for it only from 3.11 on.) A file with an error: what comes before that."""
    words, at, got, table = [], 0, {}, ()
    while at < len(text):
        m = TOML.match(text, at)
        if not m:
            break
        at = m.end()
        words += [m.group(1)] if m.group(1) else []
    words = (words + ["\n"])[::-1]                  # (the next one is the last)

    def plain(word):
        if word[:3] in ('"""', "'''"):
            return word[3:-3]
        return json.loads(word) if word[0] == '"' else word.strip("'")

    def path():
        parts = [plain(words.pop())]
        while words[-1] == ".":
            words.pop()
            parts.append(plain(words.pop()))
        return tuple(parts)

    def pair(before):
        key = before + path()
        if words.pop() != "=":
            raise ValueError("a key without a value")
        depth, value = 0, []
        if words[-1] == "{":
            words.pop()
            while words[-1] != "}":
                if words[-1] in (",", "\n"):
                    words.pop()
                else:
                    pair(key)
            words.pop()
            return
        while depth or words[-1] not in (",", "}", "\n"):
            w = words.pop()
            depth += (w in ("[", "{")) - (w in ("]", "}"))
            value.append(w)
        if value and value[0] != "[":
            got[key] = plain(value[0]) if len(value) == 1 else "".join(value)

    try:
        while words:
            if words[-1] == "\n":
                words.pop()
            elif words[-1] == "[":
                words.pop()
                many = words[-1] == "["             # ([[a]]: a list of tables)
                if many:
                    words.pop()
                table = path() + (("[]",) if many else ())
                for _ in range(1 + many):
                    if words.pop() != "]":
                        raise ValueError("a table without its end")
            else:
                pair(table)
    except (IndexError, ValueError):
        pass
    return got


def out_of_reach(text):
    """Why commands in Codex's sandbox can't reach the coordinator, or None. text: Codex's config.toml. Its Windows sandboxes
    "elevated" and "mxc" close 127.0.0.1 too when commands have no network (codex-rs, windows-sandbox-rs/src/wfp/loopback.rs and
    mxc-sandbox/src/policy.rs). `loadcap run` would run the command without the queue there, so there is nothing to gain."""
    got = {".".join(k): v.lower() for k, v in toml_settings(text).items()}
    if got.get("sandbox_mode") == "danger-full-access":
        return None
    if "default_permissions" in got:        # (a profile of the user's own: what it allows can't be told from here)
        return None if got["default_permissions"] == ":danger-full-access" else 'the permissions "%s"' % got["default_permissions"]
    if got.get("sandbox_workspace_write.network_access") == "true" and got.get("sandbox_mode") != "read-only":
        return None
    kind = got.get("windows.sandbox") or ("elevated" if got.get("features.elevated_windows_sandbox") == "true" else "")
    if not kind and got.get("features.prefer_mxc") == "true":
        kind = "mxc"
    return 'its sandbox "%s"' % kind if kind in ("elevated", "mxc") else None


def codex_config():
    base = os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")
    try:
        with open(os.path.join(base, "config.toml"), encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


# ------------------------------------------------------------------------------------------------------ the new line
def rewrite(command, cwd, hook, agent="claude", env=os.environ, sizes=None):
    """The line with its heavy commands behind `loadcap run`, or None to leave it alone. hook: pre_tool_use.py, whose list
    of heavy commands, permission rules and lease sizes are used. sizes: as in its rewrite()."""
    if env.get("LOADCAP_HOOK", "").lower() in ("0", "off", "no", "false"):
        return None
    cmds, found, known, seven = parse(command), [], True, is_seven()
    line, folder, folders = command, cwd, {cwd or ""}
    hook.session_in(cwd, env)
    if not seven and any(c.chained for c in cmds):
        return None     # (Windows PowerShell has no && and ||: its error message is to show the line as the agent wrote it)
    sure = any_shell(command, cmds) if agent == "codex" else cmds
    # (Codex's sandbox can take Windows PowerShell although PowerShell 7 is there: what holds in both)
    versions = (False, True) if agent == "codex" else (seven,)
    for n, c in enumerate(cmds):
        try:
            hits = [_heavy(c, cmds[n + 1:], cwd, hook, v, agent) for v in versions] if known and c in sure else [None]
        except UNREADABLE:                  # (a package script with a loop, say: as in pre_tool_use.py)
            hits = [None]
        if all(hits):
            found.append((c, hits[0]))
            folders.add(cwd or "")
        known = known and changes_nothing(c, cwd)
        if c.name in CD:
            to = c.words[1] if len(c.words) == 2 else None
            cwd = os.path.normpath(os.path.join(cwd, to.text)) if cwd and to and to.static and to.text[:1] not in "-+" else None
    pipelines = [c.pipeline for c, _ in found]
    if not found or len(set(pipelines)) < len(pipelines):
        return None     # (two leases in one pipeline could wait for each other for ever)
    exe = hook.find_loadcap()
    if not exe:
        raise hook.NotInstalled()
    if agent == "codex" and (not on_path(exe, folders) or out_of_reach(codex_config())):
        return None     # (no way to write a path with backslashes that all three shells start)
    st = hook.settings_started()
    if not st:
        return None
    ours = list(hook._claude_rules(folder or "/", True, "PowerShell")) if agent == "claude" else []
    # (no quotes: Codex hands a line to cmd with a backslash before each of them)
    start = "loadcap" if agent == "codex" else call(exe)
    for c, hit in reversed(found):
        size = hook.lease_size(hit[1], hit[2], st)
        if not size:
            return None
        if sizes is not None:
            sizes.insert(0, hit[:1] + size + (hit[3:] if st.get("finds_sizes") else ()))
        quiet = "-q " if c.redirected or sum(1 for x in cmds if x.pipeline == c.pipeline) > 1 else ""
        at = c.words[0].start
        # (a rule for the line with sizes, as in hook.front(). No plain 3.5: PowerShell could write it with a comma)
        sized = "--approx-cpu %d --approx-ram '%g' --label %s " % (size[0], size[1], quote(hit[0]))
        old, new = ("%s run %s%s-- %s" % (start, quiet, more, command[at:c.words[-1].end]) for more in (sized, ""))
        for rule in ours:
            rule.line = rule.line.lower()
        if any(hook.misses(rule, old.lower(), new.lower()) for rule in ours):
            quiet += sized
        command = "%s%s run %s-- %s" % (command[:at], start, quiet, command[at:])
    starts = [c.words[0].start for c in cmds] + [None]
    own = [line[a:b].rstrip("|&; \t\r\n").lower() for a, b in zip(starts, starts[1:]) if a in [c.words[0].start for c, _ in found]]
    own = [(text, "\0 run -- " + text) for text in own]             # (each heavy command by itself: see _insertion() there)
    # (`PowerShell(cd web; cargo build)`: as in pre_tool_use.py, but it is read again, for RULES has only the words of a rule here)
    for rule in hook._claude_rules(folder or "/", tool="PowerShell") if agent == "claude" else ():
        rule.line = rule.line and rule.line.lower()
        if any(hook.misses(rule, old, new) for old, new in [(line.lower(), command.lower())] + own) or any(
                hook.allows_only(rule, start.lower() + " run -- " + old, old) for old, _ in own):
            return None
    return command


def _heavy(c, rest, cwd, hook, seven, agent):
    """What heavy() says, if this command is heavy and means the same behind `loadcap run`."""
    args = c.words[1:]
    argv = [short_name(c.words[0].text)] + [w.text for w in args]
    argv[0] = next((n for n in hook.HEAVY if n.lower() == argv[0]), argv[0])
    kind = program(c.words[0].text, cwd)
    if not c.words[0].static or not same_behind_loadcap(kind, args):
        return None
    if c.errors == "kept" and not seven:
        return None     # Windows PowerShell adds the name of the program and the line to its errors: they would differ
    if c.errors and kind == "script" and not (seven and c.errors == "kept" and any(x.pipeline == c.pipeline for x in rest)):
        return None     # what a script's own programs write to stderr takes other ways than that of `loadcap run`
    if c.to_file and kind == "script" and seven:
        return None     # PowerShell 7 writes a program's bytes into the file as they are, but a script's output line by line
    for x in rest:
        # `| Select-Object -First 5` ends the program early, and what it has done by then may differ
        if x.pipeline == c.pipeline and (x.name not in HARMLESS or any(w.text.lower().startswith(("-f", "-i")) for w in x.words)):
            return None
    hit = hook.heavy(argv, cwd)
    lower, there = [w.lower() for w in argv], cwd or os.getcwd()
    forms = []                      # (a rule can name any of them: `npx vite build`, `vite build`, ...)
    forms.append(hook.unwrap(lower, forms))
    # (...and the program by its path. A rule for the text of the line from its start wouldn't do: `cd x; .\\gradlew.bat build`)
    forms = [[way] + f[1:] for f in forms + [[c.words[0].text] + lower[1:]] if f for way in hook.windows_names(f[0])]
    if not hit or hook.has_rule(agent + "-windows", there, *forms):
        return None
    # (first by its path: `./gradlew build` in the project's file is `.\gradlew.bat build` here, and may stand beside `gradlew build`)
    ways = (c.words[0].text.replace("\\", os.sep), argv[0])
    entry = next((e for e in (hook.listed([way] + argv[1:], cwd)[0] for way in ways) if e), None)
    if entry == "never" and not hook.wants_the_queue(agent + "-windows", there, *forms):
        return None     # (the sizes in a project's .loadcap.json are read by `loadcap run`)
    return hit


if __name__ == "__main__":
    sys.exit("this is a part of pre_tool_use.py")
