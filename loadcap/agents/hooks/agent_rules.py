"""The user's own permission rules in other agents than Codex, Claude Code and Gemini CLI, as patterns for other_agents.py.

A command that one of them names stays as it is (a rule is a pattern or a compiled regular expression). Rules in files are read from there; rules in options
(`copilot --deny-tool='shell(cargo:*)'`) are in no file, so the command lines of the programs above this one are read too.
Every error is raised: the caller then leaves the command alone.
"""
import glob
import json
import os
import re
import subprocess
import sys

import pre_tool_use as hook

QWEN_SHELL = r"\b(?:Bash|Shell|ShellTool|run_shell_command)\("
MAC = "/Library/Application Support"
PROC = "/proc"


def home_of(agent):
    """The agent's own folder: where its variable points, or the one in the home folder."""
    variable = {"cline": "CLINE_DIR", "copilot": "COPILOT_HOME"}[agent]
    return os.environ.get(variable) or os.path.join(os.path.expanduser("~"), "." + agent)


def qwen_home():
    return os.path.abspath(os.path.expanduser(os.environ.get("QWEN_HOME") or os.path.join("~", ".qwen")))


def command_lines():
    """The command lines of the processes above this one, up to eight: the hook's shell, the agent, its launcher."""
    try:
        out = subprocess.run(["/bin/ps", "-axww", "-o", "pid=,ppid=,command="], stdout=subprocess.PIPE, check=True).stdout
    except (FileNotFoundError, subprocess.CalledProcessError):          # (NixOS and small containers have none, Alpine's knows no `command`)
        look = _read_proc
    except PermissionError:
        if sys.platform != "darwin":
            raise
        look = _ask_kernel()            # (`qwen -s`: macOS starts no setuid program in a sandbox, and ps is one)
    else:
        table = {}
        for line in out.decode("utf-8", "replace").splitlines():
            pid, ppid, command = (line.split(None, 2) + ["", ""])[:3]
            table[int(pid)] = (int(ppid), command)
        look = table.get
    pid, found = os.getppid(), []
    while pid > 1 and len(found) < 8:
        ppid, command = look(pid) or (0, "")
        found.append(command)
        pid = ppid
    return found


def _read_proc(pid):
    """pid -> (ppid, command line), without ps. Linux only."""
    with open("%s/%d/stat" % (PROC, pid), "rb") as f:
        ppid = int(f.read().rpartition(b")")[2].split()[1])         # (the name in the brackets can have any character)
    with open("%s/%d/cmdline" % (PROC, pid), "rb") as f:
        return ppid, f.read().rstrip(b"\0").replace(b"\0", b" ").decode("utf-8", "replace")


def _ask_kernel():
    """-> a function: pid -> (ppid, command line), without ps. macOS only."""
    import ctypes
    import struct
    lib = ctypes.CDLL(None, use_errno=True)

    def look(pid):
        info = ctypes.create_string_buffer(64)
        if lib.proc_pidinfo(pid, 13, ctypes.c_uint64(0), info, 64) != 64:       # PROC_PIDT_SHORTBSDINFO
            raise OSError(ctypes.get_errno(), "proc_pidinfo")
        ppid, uid = struct.unpack_from("I", info, 4)[0], struct.unpack_from("I", info, 36)[0]
        if uid != os.getuid():
            return ppid, ""             # (login, say: its command line can't be read, and it is not the agent)
        size = ctypes.c_size_t(1 << 20)                                         # (ARG_MAX)
        args = ctypes.create_string_buffer(size.value)
        if lib.sysctl((ctypes.c_int * 3)(1, 49, pid), 3, args, ctypes.byref(size), None, ctypes.c_size_t(0)):     # KERN_PROCARGS2
            raise OSError(ctypes.get_errno(), "sysctl")
        # the number of arguments, the program's path, zeros, the arguments, the environment
        rest = args.raw[4:size.value].partition(b"\0")[2].lstrip(b"\0")
        return ppid, b" ".join(rest.split(b"\0")[:struct.unpack_from("i", args)[0]]).decode("utf-8", "replace")
    return look


def _read(path):
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8") as f:
        return f.read()


INSIDE = r'((?:[^"\\]|\\.)*)'           # what stands between two quotes in JSON


def _strings(pattern, text):
    """The group of each match, decoded. (Settings may hold comments, so they are read as text.)"""
    return [json.loads('"%s"' % s) for s in re.findall(pattern, text)]


def _prefix(rule):
    """`git:*` is git and what follows it."""
    return rule[:-2] if rule.endswith(":*") else rule


def _in_options(names):
    """(An option's end is not to be seen in `ps`, so a rule ends at the last bracket before a space, a comma or the end.)"""
    for line in command_lines():
        for m in re.finditer(names + r"(.*?)\)(?=[\s,]|$)", line):
            yield _prefix(m.group(1))


def antigravity():
    """`command(cargo build)` is a command that begins with these words, `command(regex:...)` a pattern for one. They are in the settings of the CLI, in config.json (for all of Antigravity's
    programs) and in one file for each project."""
    home = os.path.join(os.path.expanduser("~"), ".gemini")
    texts = [_read(p) for p in [os.path.join(home, "antigravity-cli", "settings.json"), os.path.join(home, "config", "config.json")]
             + glob.glob(os.path.join(glob.escape(home), "config", "projects", "*.json"))]
    for line in command_lines():
        if re.match(r"(?:\S*/)?agy\s(?:.*\s)?--settings[ =]", line):
            if "{" not in line:
                raise ValueError("a settings file on the command line")     # (`ps` doesn't show where its path ends)
            texts.append(line)
    rules = []
    for text in texts:
        for rule in _strings(r'"(?:command|unsandboxed)\(' + INSIDE + r'\)"', text):
            if not rule.startswith("regex:"):
                rules.append(rule)
            elif rule[6:].strip() not in (".*", ".+"):
                rules.append(re.compile("(?:%s)(?:\\s.*)?" % rule[6:], re.S))
    return rules


def copilot(cwd):
    dirs = list(hook._project_dirs(cwd))
    worktree = not dirs or not os.path.isdir(os.path.join(dirs[-1], ".git"))     # (Copilot saves under the main worktree's path)
    text = _read(os.path.join(home_of("copilot"), "permissions-config.json")) or _read(os.path.join(home_of("copilot"), "permissions-config"))
    rules = []
    for place, saved in ((json.loads(text).get("locations") or {}) if text else {}).items():
        if worktree or os.path.realpath(place) in dirs:
            for approval in saved.get("tool_approvals") or []:
                rules += [_prefix(c) for c in approval.get("commandIdentifiers") or []]
    for path in (MAC + "/GitHubCopilot/managed-settings.json", "/etc/github-copilot/managed-settings.json"):
        rules += map(_prefix, _strings(r'"(?:Bash|Shell)\(' + INSIDE + r'\)"', _read(path)))
    return rules + list(_in_options(r"\bshell\("))


def cursor(cwd):
    """`Shell(...)` in the files of the command line program, terminalAllowlist in those of both. `npm:install*` is npm with such arguments."""
    env, home = os.environ, os.path.join(os.path.expanduser("~"), ".cursor")
    own = env.get("CURSOR_CONFIG_DIR") or (os.path.join(env["XDG_CONFIG_HOME"], "cursor") if env.get("XDG_CONFIG_HOME") else home)
    paths = [os.path.join(d, n) for d in (home, own) for n in ("cli-config.json", "permissions.json")]
    paths += [os.path.join(d, ".cursor", n) for d in hook._rule_dirs(cwd) for n in ("cli.json", "permissions.json")]
    rules = []
    for text in map(_read, paths):
        rules += _strings(r'"\s*(?:Bash|Shell)\s*\(' + INSIDE + r'\)\s*"', text)
        for entries in re.findall(r'"terminalAllowlist"\s*:\s*\[((?:[^"\]]|"(?:[^"\\]|\\.)*")*)', text):
            rules += _strings('"' + INSIDE + '"', entries)
    return [_prefix(r) for r in rules] + [r.replace(":", " ", 1) for r in rules if ":" in r]


def qwen(cwd):
    """(In the middle of a rule `:*` is ` *`. The call can name another folder: its project's rules, too.)"""
    env = os.environ
    paths = [os.path.join(d, ".qwen", "settings*.json") for d in map(glob.escape, hook._rule_dirs(cwd))]
    paths = [p for pattern in paths for p in glob.glob(pattern)] + [os.path.join(qwen_home(), "settings.json")]
    for name, variable in (("settings.json", "QWEN_CODE_SYSTEM_SETTINGS_PATH"), ("system-defaults.json", "QWEN_CODE_SYSTEM_DEFAULTS_PATH")):
        paths += [env[variable]] if env.get(variable) else [MAC + "/QwenCode/" + name, "/etc/qwen-code/" + name]
    rules = []
    for path in paths:
        rules += map(_prefix, _strings('"' + QWEN_SHELL + INSIDE + r'\)"', _read(path)))
    return [r.replace(":*", " *") for r in rules + list(_in_options(QWEN_SHELL))]
