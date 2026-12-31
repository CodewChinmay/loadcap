"""What `make test` and `just build` start: the shell lines of a target or a recipe with those of all that it depends on, for
heavy_commands.py. Nothing is run or included. What this small reader can't know becomes a variable (UNKNOWN) or a line None."""
import os
import re
import stat
import sys

UNKNOWN = "$NOT_KNOWN"              # (as a variable of the shell, whose value nobody knows here either)
# (a Makefile may be hostile: what grows without end is given up, with a ValueError)
MOST_BYTES, MOST_LINES, MOST_READS, MOST_STEPS = 400000, 400, 40, 20000
reads, files = 0, {}                # how often read() was called for the command at hand; what has been read, by path
SHELL = re.compile(r"(?:/usr/bin/env\s+)?(?:\S*/)?(?:sh|bash|zsh|dash|ksh)(?:\s|$)")
MAKEFILES = ("GNUmakefile", "makefile", "Makefile")
MAKE_PLAIN = re.compile(r"-[skBwi]+$|-O\w*$|--(silent|quiet|keep-going|always-make|(no-)?print-directory|output-sync(=\w+)?|ignore-errors)$")
MAKE_VALUE = re.compile(r"(?:override\s+)?([\w.-]+)\s*(\?=|:{0,3}=|\+=|!=)\s*(.*)$")
MAKE_KNOWN = {"MAKE": "make", "RM": "rm -f", "CC": "cc", "CXX": "c++", "AR": "ar", "SHELL": "/bin/sh", "CURDIR": "."}
JUST_VALUE = re.compile(r"(?:export\s+)?([A-Za-z_][\w-]*)\s*:=\s*(.*)$")
JUST_RECIPE = re.compile(r"@?([A-Za-z_][\w-]*)(\s.*)?$", re.S)
JUST_PARAMETER = re.compile(r"([+*]?)\$?([A-Za-z_][\w-]*)(?:\s*=\s*('[^']*'|\"[^\"]*\"|\S+))?")
JUST_BEFORE = re.compile(r"\(([^()]*)\)|(&&)|([A-Za-z_][\w-]*)|(\S)")
JUST_WORD = re.compile(r"('[^']*'|\"[^\"\\]*\")|([A-Za-z_][\w-]*)|\S+")
HERE = {"unix": os.name != "nt", "windows": os.name == "nt", "macos": sys.platform == "darwin", "linux": sys.platform.startswith("linux"),
        "openbsd": False, "freebsd": False, "netbsd": False, "dragonfly": False, "android": False}
HARMLESS = {"private", "group", "doc", "no-exit-message", "exit-message", "parallel", "default", "positional-arguments"} | set(HERE)


class Rule(object):
    """A target or a recipe. lines: None for one that can't be known. own: variables that only it sets. before, after: what it
    depends on, [name, arguments...] each."""

    def __init__(self, parameters=()):
        self.lines, self.before, self.after, self.own, self.parameters = [], [], [], set(), list(parameters)
        self.at_once, self.complete = False, False


def _text(path):
    if path not in files:
        with os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)), encoding="utf-8", errors="replace") as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):      # (a link to /dev/zero has no end)
                raise ValueError("not a file of the usual kind")
            text = f.read(MOST_BYTES + 1)
        files[path] = None if len(text) > MOST_BYTES else text.replace("\r\n", "\n")
    return files[path]


def _colon(line, equals=":="):
    """Where the names end: (names, ":" or "::", the rest), or None when a variable is set there. Not inside $(...) or quotes.
    equals: what sets one (for just, `=` is only the default of a parameter)."""
    for m in re.finditer(r"\$[({][^(){}$]{0,200}[)}]|'[^']{0,200}'|\"[^\"]{0,200}\"|::?|=", line):
        if m.group()[0] in equals:
            return None if m.group() == "=" or line[m.end():m.end() + 1] == "=" else (line[:m.start()].strip(), m.group(), line[m.end():].strip())
    return None


def _goes_on(line):
    return (len(line) - len(line.rstrip("\\"))) % 2


def _simple(name):
    return name if re.match(r"[\w.:/-]{1,40}$", name) else ""


def read(prog, args, cwd):
    """(label, names asked for, [(folder, line or None)], how many at once: a number or None for all), or None."""
    global reads
    reads += 1
    if reads > MOST_READS:
        raise ValueError("too many Makefiles in Makefiles")
    found = (_just if prog == "just" else _make)(args, cwd)
    if not found or len(found[1]) > MOST_LINES:
        return None
    names, lines, at_once = found
    return " ".join([prog] + [n for n in map(_simple, names) if n]), names, lines, at_once


# --------------------------------------------------------------------------------------------------------------- make
def _make_words(args, cwd):
    """(targets, variables, folder, how many at once), or None when there is an option that isn't known here."""
    targets, given, at_once, i = [], {}, 1, 0
    while i < len(args):
        a, more = args[i], args[i + 1] if i + 1 < len(args) else ""
        folder = re.match(r"(?:-C|--directory=)(.+)$", a)
        jobs = re.match(r"(?:-j|--jobs=)(\d*)$|--jobs$", a)
        value = re.match(r"([A-Za-z_][\w.-]*):{0,2}=(.*)$", a, re.S)
        if a in ("-C", "--directory") or folder:
            cwd = os.path.normpath(os.path.join(cwd, folder.group(1) if folder else more))
            i += not folder
        elif jobs:
            number = jobs.group(1) or (more if more.isdigit() else "")
            i += bool(number and not jobs.group(1))
            at_once = int(number) if number else None
        elif value:
            given[value.group(1)] = value.group(2)
        elif a[:1] == "-" and not MAKE_PLAIN.match(a) or "$" in a:
            return None
        elif a[:1] != "-":
            targets.append(a)
        i += 1
    return targets, given, cwd, at_once


class _Makefile(object):
    def __init__(self, text, given):
        self.rules, self.values, self.given, self.first, self.steps = {}, {}, given, "", 0
        self.open = False                   # there may be more, in another file
        now, inside, raw, i = [], 0, text.split("\n"), 0        # now: the rules whose recipe this is; inside: of how many conditions
        while i < len(raw):
            line, recipe = raw[i], raw[i][:1] == "\t" and bool(now)
            parts = [line]
            while _goes_on(raw[i]) and i + 1 < len(raw):
                i += 1
                parts[-1] = parts[-1] if recipe else parts[-1][:-1]
                parts.append(raw[i][raw[i][:1] == "\t":] if recipe else raw[i].strip())
            line, i = ("\n" if recipe else " ").join(parts), i + 1
            if recipe:
                for rule in now:
                    rule.lines.append(None if inside else line[1:])
                continue
            line = re.sub(r"(?<!\\)#.*", "", line).strip()
            word = line.split(None, 1)[0] if line else ""
            if word in ("ifeq", "ifneq", "ifdef", "ifndef") or word.startswith(("ifeq(", "ifneq(")):
                inside += 1
            elif word == "endif":
                inside -= 1
            elif word == "define":
                self.values[line.split()[1] if len(line.split()) > 1 else ""] = None
                while i < len(raw) and raw[i].strip() != "endef":
                    i += 1
            elif word in ("include", "-include", "sinclude", "load") or re.match(r"\$[({](eval|call|foreach)\b", line):
                self.open = True
            elif word and word not in ("else", "vpath", "unexport", "undefine"):
                now = self._line(line, inside) or []

    def _line(self, line, inside):
        """Takes a variable, or the first line of a rule, whose Rules it returns."""
        value = MAKE_VALUE.match(re.sub(r"^export\s+", "", line))
        if value:
            name, how, text = value.groups()
            old = self.values.get(name, "")
            if how == "?=" and (name in self.values or name in os.environ):
                return None
            unknown = inside or how == "!=" or (how == "+=" and old is None)
            self.values[name] = None if unknown else old + " " + text if how == "+=" else text
            return None
        rule = _colon(line)
        if not rule:
            return [Rule()]                 # (whatever it is, the lines below belong to it)
        names, rest = self.expand(rule[0], "").split(), rule[2]
        own = MAKE_VALUE.match(re.sub(r"^(export|private)\s+", "", rest))
        if own:                             # (`test: GOFLAGS = -race`)
            for n in names:
                self.rules.setdefault(n, Rule()).own.add(own.group(1))
            return None
        rest, semicolon, first = rest.partition(";")
        rules = []
        for n in names:
            if "%" in n or n[:1] == "." and "/" not in n or UNKNOWN in n:
                rules.append(Rule())
                continue
            self.first = self.first or n
            r = self.rules.setdefault(n, Rule())
            if inside and r.lines or inside and r.complete:
                r.lines = [None]
            r.before += [[p] for p in self.expand(rest.replace("|", " "), n).split()]
            r.complete = True
            if inside:
                r.lines.append(None)        # (perhaps there is another one of this name)
            if semicolon:
                r.lines.append(first)
            rules.append(r)
        return rules

    def expand(self, text, target, own=(), depth=0):
        """The text with the values of its variables, and UNKNOWN for what only make can find out."""
        out, i = [], 0
        self.steps += 1 + len(text) // 100
        if self.steps > MOST_STEPS:
            raise ValueError("too many variables in variables")
        while i < len(text):
            if text[i] != "$" or i + 1 == len(text):
                end = text.find("$", i + 1)
                out.append(text[i:end if end > 0 else len(text)])
                i += len(out[-1])
                continue
            c, end = text[i + 1], i + 2
            if c in "({":
                level, close = 1, ")" if c == "(" else "}"
                self.steps += 1
                while end < len(text) and level:
                    level += (text[end] == c) - (text[end] == close)
                    end += 1
                name = text[i + 2:end - 1]
            else:
                name = c
            i = end
            shell = re.match(r"shell\s+(.*)$", name, re.S)
            if name == "$":
                out.append("$")
            elif name == "@":
                out.append(target or UNKNOWN)
            elif shell and depth < 5:       # (as the shell would write it: `$(go list ./...)`)
                inner = self.expand(shell.group(1), target, own, depth + 1)
                out.append("$(%s)" % inner if re.match(r"[A-Za-z0-9_ ./=:|&>-]*$", inner) else UNKNOWN)
            elif not re.match(r"[\w.-]+$", name) or name in own or depth >= 5:
                out.append(UNKNOWN)
            elif name in self.given:
                out.append(self.given[name])
            elif name in self.values:
                value = self.values[name]
                out.append(UNKNOWN if value is None else self.expand(value, target, own, depth + 1))
            else:
                out.append(os.environ.get(name, MAKE_KNOWN.get(name, UNKNOWN if self.open else "")))
        return "".join(out)

    def collect(self, name, folder, out, seen):
        rule = self.rules.get(name)
        if rule is None and self.open:
            out.append((folder, None))      # (else a file, or one that a pattern makes)
        if rule is None or name in seen or len(out) > MOST_LINES:
            return
        if len(seen) > MOST_LINES:
            raise ValueError("too many targets")
        seen.add(name)
        for before in rule.before:
            self.collect(before[0], folder, out, seen)
        for line in rule.lines:
            if line is not None:
                line = re.sub(r"^[@+\s-]+", "", self.expand(line, name, rule.own))
            out.append((folder, line))


def _make(args, cwd):
    asked = _make_words(args, cwd)
    if not asked:
        return None
    targets, given, folder, at_once = asked
    path = next((p for n in MAKEFILES for p in [os.path.join(folder, n)] if os.path.isfile(p)), None)
    text = path and _text(path)
    if not text or re.search(r"^\.(RECIPEPREFIX|ONESHELL)\b", text, re.M):
        return None
    file = _Makefile(text, given)
    if not SHELL.match(file.expand("$(SHELL)", "") if "SHELL" in file.values else "sh"):
        return None
    goal = file.expand("$(.DEFAULT_GOAL)", "") if ".DEFAULT_GOAL" in file.values else file.first
    names = targets or ([goal] if goal and not file.open else [])
    if not names or any(n not in file.rules for n in names):
        return None
    lines, seen = [], set()
    for n in names:
        file.collect(n, folder, lines, seen)
    return targets, lines, at_once


# --------------------------------------------------------------------------------------------------------------- just
class _Justfile(object):
    def __init__(self, text):
        self.recipes, self.values, self.settings, self.first = {}, {}, {}, ""
        now, marks, raw, i = None, [], text.split("\n"), 0
        while i < len(raw):
            line = raw[i]
            parts = [line]
            while raw[i].endswith("\\") and i + 1 < len(raw):
                i += 1
                parts[-1:] = [parts[-1][:-1], raw[i].lstrip()]
            line, i = "".join(parts), i + 1
            if line[:1] in (" ", "\t"):
                if now and line.strip():
                    now.lines.append(line.strip())
                continue
            if not line.strip() or line[:1] == "#":
                continue
            now = None
            if line[:1] == "[":             # (`[group('ci'), linux]`)
                marks += re.findall(r"([a-z-]+)(?:\([^()]*\)|\s*:\s*[^,\]]+)?\s*[,\]]", line[:300]) or ["?"]
                continue
            setting = re.match(r"set\s+([\w-]+)\s*(?::=\s*(.*))?$", line)
            alias = re.match(r"alias\s+([\w-]+)\s*:=\s*([\w-]+)\s*$", line)
            value, head = JUST_VALUE.match(line), _colon(line, ":")
            recipe = head and JUST_RECIPE.match(head[0])
            if setting:
                self.settings[setting.group(1)] = setting.group(2) or "true"
            elif alias:
                self.values["alias " + alias.group(1)] = alias.group(2)
            elif value:
                self.values[value.group(1)] = self.word(value.group(2), {})
            elif recipe:
                now = self._recipe(marks, recipe.group(1), recipe.group(2) or "", head[2])
            marks = []

    def _recipe(self, marks, name, parameters, rest):
        systems = [m for m in marks if m in HERE]
        if systems and not any(HERE[m] for m in systems):
            return None
        r = self.recipes[name] = Rule(JUST_PARAMETER.findall(parameters))
        self.first = name if "default" in marks else self.first or name
        r.at_once = "parallel" in marks
        if not set(marks) <= HARMLESS:
            r.lines.append(None)            # (`[no-cd]`, `[script]`, `[confirm]`)
            r.complete = True
        to = r.before
        for call, then, plain, other in JUST_BEFORE.findall(re.sub(r"\s#.*", "", rest)):
            if then:
                to = r.after
            elif other:
                to.append([])
            else:
                to.append([plain] if plain else [m.group() for m in JUST_WORD.finditer(call)])
        return r

    def word(self, text, own):
        """The value of a text in quotes or of a variable, else UNKNOWN."""
        text = text.strip()
        if re.match(r"'[^']*'$|\"[^\"\\]*\"$", text):
            return text[1:-1]
        return own.get(text, self.values.get(text, UNKNOWN))

    def collect(self, call, folder, out, seen):
        """Takes the words behind `just` that this recipe takes, and returns the rest."""
        name = self.values.get("alias " + call[0], call[0]) if call else ""
        rule, rest, own = self.recipes.get(name), call[1:], {}
        if rule is None:
            out.append((folder, None))
            return []
        for many, parameter, default in rule.parameters:
            if many:
                own[parameter], rest = " ".join(rest) or (self.word(default, own) if default else ""), []
            elif rest:
                own[parameter], rest = rest[0], rest[1:]
            elif default:
                own[parameter] = self.word(default, own)
            else:
                raise ValueError("an argument is missing")
        key = (name, tuple(sorted(own.items())))
        if key in seen or len(out) > MOST_LINES:
            return rest
        if len(seen) > MOST_LINES:
            raise ValueError("too many recipes")
        seen.add(key)

        def others(calls):
            for c in calls:
                self.collect(c[:1] + [self.word(w, own) for w in c[1:]], folder, out, seen)
        others(rule.before)
        lines = [None] if rule.complete or rule.lines[:1] and rule.lines[0].startswith("#!") else rule.lines
        for line in lines:
            if line is not None:
                line = re.sub(r"^[@?-]+", "", line)
                line = re.sub(r"\{\{([^{}]*)\}\}", lambda m: self.word(m.group(1), own), line)
                if "{{" in line or call[1:] and "positional-arguments" in self.settings and re.search(r"\$[@*1-9]", line):
                    line = None
            out.append((folder, line))
        others(rule.after)
        self.together = getattr(self, "together", False) or rule.at_once and len(rule.before) > 1
        return rest


def _just(args, cwd):
    while args and args[0] in ("-q", "--quiet", "-v", "--verbose"):
        args = args[1:]
    if any("$" in a for a in args) or args and (args[0][:1] == "-" or "=" in args[0]):
        return None
    folder, path = cwd, None
    while not path:
        found = [n for n in os.listdir(folder) if n.lower() in ("justfile", ".justfile")] if os.path.isdir(folder) else []
        path = os.path.join(folder, found[0]) if found else None
        above = os.path.dirname(folder)
        if not path and above == folder:
            return None
        folder = folder if path else above
    text = _text(path) if os.path.isfile(path) else None
    if not text:
        return None
    file = _Justfile(text)
    shell = re.match(r"\[\s*['\"]([^'\"]+)", file.settings.get("shell", "['sh']"))
    if not shell or not SHELL.match(shell.group(1)):
        return None
    if "working-directory" in file.settings:
        folder = os.path.normpath(os.path.join(folder, file.word(file.settings["working-directory"], {})))
    names, lines, seen, rest = [], [], set(), list(args) or [file.first]
    while rest:
        if file.values.get("alias " + rest[0], rest[0]) not in file.recipes:
            return None
        names.append(rest[0])
        rest = file.collect(rest, folder, lines, seen)
    return names, lines, None if getattr(file, "together", False) else 1
