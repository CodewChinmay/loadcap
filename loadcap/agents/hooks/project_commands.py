"""Reads `.loadcap.json`, the file in which a project says what its commands need, and finds the entry for a command.

One reader for both who need it: `loadcap run` (loadcap/project_file.py) and the agents' hook (pre_tool_use.py), which
can't import loadcap. So the standard library only, and little of it.

The file comes with a repository and may be hostile. Everything in it is checked here, and what comes out is numbers and
the word "never" for commands, and names of slots: no program to run, no path to open, no setting. What takes something away
from the user ("never", max_ram, max_cpu) counts only after they agreed to this very text (agreed()). docs/SECURITY_REVIEW.md, "The project file".
"""
import hashlib
import json
import os
import re
import stat

NAME = ".loadcap.json"
# (docs/loadcap.schema.json says the same for editors. "$schema" in the file is for them: allowed, and never opened)
NEVER = "never"                 # the hook leaves this command alone
HEAVY = "heavy"                 # the hook queues it, with the sizes loadcap works out itself
# what an entry can ask for: the numbers with the largest one taken (cores, GB), and the name of a slot (as in slots_cmd.py)
KEYS = {"cpu": 1024, "ram": 16384, "max_cpu": 1024, "max_ram": 16384, "disk": 16384}
SLOT = re.compile(r"[a-z0-9][a-z0-9-]{0,31}\Z")
LIMITS = {"cpu": "max_cpu", "ram": "max_ram"}
MAX_BYTES, MAX_COMMANDS, MAX_NAME = 65536, 200, 200
SIZE = re.compile(r"([0-9]{1,9}(?:\.[0-9]{1,9})?)\s*(gb|g|mb|m)?$", re.I)
INTERPRETERS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "python", "node", "ruby", "perl", "php"}


class Ignored(Exception):
    """The file is not used at all. str() says why."""


def find(cwd):
    """The nearest .loadcap.json from cwd up to the top of its Git repository, or None. Never one above the repository, in
    the home folder, or outside a repository: whoever can write to a folder above would speak for the project."""
    home, d, found = os.path.realpath(os.path.expanduser("~")), os.path.realpath(cwd), None
    while d != home:
        if found is None and os.path.lexists(os.path.join(d, NAME)):
            found = os.path.join(d, NAME)
        if os.path.lexists(os.path.join(d, ".git")):
            return found
        if os.path.dirname(d) == d:
            break
        d = os.path.dirname(d)
    return None


def agreements():
    """The folder with an empty file for each text that the user agreed to, named after its hash. (By text and not by path:
    all worktrees of a repository have the same one, and the same text asks for the same.)"""
    return os.path.join(os.path.expanduser(os.environ.get("LOADCAP_HOME") or "~/.loadcap"), "trusted-projects")


def agreed(file):
    return os.path.isfile(os.path.join(agreements(), file.digest))


class File(object):
    """commands: {command: "never" or {cpu, ram, max_cpu, max_ram, disk, slot}, each only if given}. problems: with one, the file is not used."""

    def __init__(self, commands, problems, digest):
        self.commands, self.problems, self.digest = commands, problems, digest

    def needs_a_yes(self):
        """What the user has to agree to: [(command, "never", None) or (command, "max_cpu" or "max_ram", the limit)]."""
        return [(name, NEVER, None) for name, v in self.commands.items() if v == NEVER] + [
            (name, k, v[k]) for name, v in self.commands.items() if v != NEVER for k in LIMITS.values() if k in v]


def _bytes(path):
    if os.path.islink(path):
        raise Ignored("it is a link")
    try:
        # (not through a link that comes in between, and without waiting for a named pipe)
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError as e:
        raise Ignored("it can't be read: %s" % (e.strerror or "error"))
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Ignored("it is not a regular file")
        raw = f.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise Ignored("it is larger than %d KB" % (MAX_BYTES // 1024))
    return raw


def _once(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise Ignored("%s is in it twice" % shown(k))
        out[k] = v
    return out


def shown(name):
    """A text of the file for the terminal: no control characters, nothing that changes the direction of writing. (A command in
    full: who agrees to it has to see all of it.)"""
    return ascii(name[:MAX_NAME])


def _number(key, v):
    """-> the number, or a text that says what is wrong."""
    cores = key in ("cpu", "max_cpu")
    if not cores and isinstance(v, str):
        m = SIZE.match(v.strip())
        v = float(m.group(1)) / (1024 if (m.group(2) or "g")[0] in "mM" else 1) if m else None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 < v <= KEYS[key]:     # (NaN is no such number either)
        return "%s must be a number %sabove 0 and at most %d" % (key, "" if cores else 'of GB (6, "6GB", "512MB") ', KEYS[key])
    return float(v)


def read(path):
    """-> File. Raises Ignored."""
    raw = _bytes(path)
    try:
        data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_once)      # (Windows PowerShell and Notepad may put a mark in front)
    except UnicodeDecodeError:
        raise Ignored("it is not UTF-8 text")
    except (ValueError, RecursionError) as e:
        raise Ignored("it is not valid JSON%s" % (" (line %d: %s)" % (e.lineno, e.msg) if isinstance(e, json.JSONDecodeError) else ""))
    entries = data.get("commands") if isinstance(data, dict) else None
    if not isinstance(entries, dict):
        raise Ignored('it needs the form {"commands": {"npm run build": {"cpu": 4, "ram": "6GB"}}}')
    if len(entries) > MAX_COMMANDS:
        raise Ignored("it has more than %d commands" % MAX_COMMANDS)
    commands, problems = {}, ["%s is not known" % shown(k) for k in data if k not in ("commands", "$schema")]
    for name, v in entries.items():
        if not name.strip() or len(name) > MAX_NAME or not name.isprintable():
            problems.append("%s is not a command of at most %d plain characters" % (shown(name), MAX_NAME))
        elif v in (NEVER, HEAVY):
            commands[name] = NEVER if v == NEVER else {}
        elif not isinstance(v, dict):
            problems.append('%s must have sizes such as {"cpu": 4, "ram": "6GB"}, "never" or "heavy"' % shown(name))
        else:
            sizes = {k: _number(k, v[k]) for k in KEYS if k in v}
            bad = [s for s in sizes.values() if isinstance(s, str)] or [
                "%s is more than %s" % (k, most) for k, most in LIMITS.items() if sizes.get(k, 0) > sizes.get(most, KEYS[most])]
            if "slot" in v and not (isinstance(v["slot"], str) and SLOT.match(v["slot"])):
                bad.append("slot must be a name of up to 32 small letters, digits and -, for example simulator")
            problems += ["%s: %s" % (shown(name), b) for b in bad]
            problems += ["%s: %s is not known (%s)" % (shown(name), shown(k), ", ".join(KEYS) + ", slot") for k in v if k != "slot" and k not in KEYS]
            if not bad:
                commands[name] = dict(sizes, **({"slot": v["slot"]} if "slot" in v else {}))
    return File(commands, problems, hashlib.sha256(raw).hexdigest())


# ------------------------------------------------------------------------------------- which entry is for a command
EXTENSION = r"(?i)\.(exe|cmd|bat)$"


def program(word):
    name = re.sub(EXTENSION + r"|(?<=.)@.*$", "", os.path.basename(word))
    return "python" if re.match(r"python[0-9.]*$", name) else "pytest" if name == "py.test" else name


def inside(word, folder, cwd):
    """`../scripts/check.sh`, typed in cwd, as a path from the project's folder: `./scripts/check.sh`. None: it is not in there."""
    at = os.path.join(cwd, word)
    path = os.path.join(os.path.realpath(os.path.dirname(at)), os.path.basename(at))
    if os.path.basename(at) in ("", ".", "..") or not path.startswith(os.path.join(folder, "")):
        return None
    return "./" + os.path.relpath(path, folder).replace(os.sep, "/")


# Options that say in which folder or package a script runs, with a value (as SELECTS in heavy_commands.py)
WHERE = {"npm": {"--prefix", "-C", "-w", "--workspace"}, "pnpm": {"-C", "--dir", "-F", "--filter"}, "yarn": {"--cwd"}, "bun": {"--cwd", "-F", "--filter"}}


def anywhere(name, words):
    """`--filter web run -s e2e` -> `run e2e`: a package manager's words without what says where, and without `--silent`."""
    given, out = words, []
    if name == "yarn" and words[:1] == ["workspace"]:
        words = words[2:]
    while words and (words[0][:1] == "-" or (words[0] in ("run", "run-script") and not out)):
        option, equals, _ = words[0].partition("=")
        if option[:1] != "-":
            out.append(option)
        elif option not in WHERE[name] and option not in ("-s", "--silent"):
            break
        words = words[2 if option in WHERE[name] and not equals else 1:]
    return given if words[:1] in (["exec"], ["dlx"]) else out + words      # (`pnpm --filter web exec rm`: any program, not a script)


# What `xcodebuild` does, a word that stands anywhere (without `clean`: `clean test` is a test), and the options whose value may be such a word too
XCODE_ACTIONS = ("build", "test", "archive", "analyze", "build-for-testing", "test-without-building", "docbuild", "install")
XCODE_NAMES = ("-scheme", "-target", "-project", "-workspace", "-configuration", "-testPlan", "-derivedDataPath", "-resultBundlePath", "-archivePath",
               "-exportPath", "-clonedSourcePackagesDirPath")


def spellings(argv, folder, cwd):
    """The forms under which argv (without launchers) can be listed, as lists of words, the most exact one first."""
    name, rest = program(argv[0]), argv[1:]
    if name == "xcodebuild":        # `xcodebuild -scheme App test` is `xcodebuild test` too
        return _spellings(name, argv, folder, cwd) + [[name, a] + rest[:i] + rest[i + 1:] for i, a in enumerate(rest)
                                                      if a in XCODE_ACTIONS and not (i and rest[i - 1] in XCODE_NAMES)]
    if name in WHERE and anywhere(name, rest) != rest:              # `pnpm --filter web build` is `npm run build` too
        return _spellings(name, argv, folder, cwd) + _spellings(name, argv[:1] + anywhere(name, rest), folder, cwd)
    return _spellings(name, argv, folder, cwd)


def _spellings(name, argv, folder, cwd):
    rest = argv[1:]
    if name in INTERPRETERS and rest and rest[0][:1] != "-":        # `bash scripts/check.sh` is `./scripts/check.sh`
        script = inside(rest[0], folder, cwd)
        if script:
            return [[script] + rest[1:]]
    if name in WHERE and rest:             # `pnpm build` is `npm run build`
        if rest[0] in ("run", "run-script") and len(rest) > 1:
            return [["npm run"] + rest[1:]]
        if (name == "npm" and rest[0] in ("test", "t")) or (name in ("pnpm", "yarn") and rest[0][:1] != "-"):
            return [["npm run", "test" if rest[0] == "t" else rest[0]] + rest[1:]]
    if name == "composer" and rest[:1] in (["run"], ["run-script"]) and len(rest) > 1:      # `composer run test` is `composer test`
        return [[name] + rest[1:]]
    path = inside(argv[0], folder, cwd) if os.path.dirname(argv[0]) else None      # (on Windows also `.\gradlew`)
    paths = [path, re.sub(EXTENSION, "", path)] if path else []         # (`.\gradlew.bat` is `./gradlew` too)
    return [[p] + rest for p in paths] + [[name] + rest]


def match(commands, argv, folder, cwd, unwrap):
    """The name of the entry for a command, or None: the longest one whose words the command begins with. unwrap: the
    caller's function that leaves out launchers (`npx`, `uv run`, `python -m`, `timeout 60`)."""
    argv = unwrap(list(argv))
    if not argv:
        return None
    folder, best, most = os.path.realpath(folder), None, 0
    mine = spellings(argv, folder, os.path.realpath(cwd))
    for name in commands:
        words = unwrap(name.split())
        listed = spellings(words, folder, folder)[0] if words else []
        if len(listed) > most and any(m[:len(listed)] == listed for m in mine):
            best, most = name, len(listed)
    return best
