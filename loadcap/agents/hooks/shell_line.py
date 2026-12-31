"""Reads a shell command line for the hook (pre_tool_use.py): simple commands, and Unsure for everything else."""
import re

WORD_END = " \t\n;&|<>()"
# At the start of a command these mean shell syntax, or change what later words mean: hands off.
SYNTAX = {"if", "then", "elif", "else", "fi", "for", "foreach", "while", "until", "repeat", "do", "done", "end", "case",
          "esac", "select", "function", "coproc", "{", "}", "[[", "!", "alias", "unalias", "exec", "trap", "enable"}
ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
# $(nproc 2>/dev/null || sysctl -n hw.ncpu): no quotes, no brackets and no $, so the first ")" is the end
SIMPLE_SUBST = re.compile(r"\$\([A-Za-z0-9_ ./=:|&>-]*\)")
# (with ${PIPESTATUS[0]}, which agents write after `... | tail` to see the exit code, and ${TARGET:-debug})
SIMPLE_VAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*(?:\[(?:[0-9]+|@|\*)\]|:?-[A-Za-z0-9_./:=@%+,-]*)?\}|[0-9?#@*$-])")


class Pattern(object):
    """A regular expression that is compiled when it is first needed: the hook runs before every command of the agent, and most of
    them (`ls`, `git status`) need none of those for heavy programs."""

    def __init__(self, text, flags=0):
        self.text, self.flags = text, flags

    def match(self, s):
        return re.match(self.text, s, self.flags)       # (which keeps what it has compiled)


def without_variables(words):
    """`CI=1 cargo build` -> `cargo build`."""
    while words and ASSIGN.match(words[0]):
        words = words[1:]
    return words


class Unsure(Exception):
    """Something this small parser does not handle: leave the whole command alone."""


UNREADABLE = (Unsure, ValueError, IndexError)       # what parse() and heavy() raise


class Word(object):
    def __init__(self, start, end, text, static):
        self.start, self.end, self.text, self.static = start, end, text, static     # static: no expansion in it


class Command(object):
    """One simple command: its words, whether it has redirections, the pipeline it belongs to, and where it begins and ends
    (with the redirections)."""

    def __init__(self, pipeline):
        self.words, self.redirected, self.pipeline, self.start, self.end = [], False, pipeline, None, 0


def _expansion(s, i):
    """The end of the $... at s[i], or None when the $ is a literal dollar sign."""
    m = SIMPLE_VAR.match(s, i) or SIMPLE_SUBST.match(s, i)
    if m:
        return m.end()
    if s[i + 1:i + 2] in ("(", "{", "[", "'"):
        raise Unsure("expansion")
    return None


def _read_word(s, i):
    start, out, static = i, [], True
    while i < len(s) and s[i] not in WORD_END:
        c = s[i]
        if c == "'":
            j = s.index("'", i + 1)         # (ValueError when it is not closed: also "leave it alone")
            out.append(s[i + 1:j])
            i = j + 1
        elif c == '"':
            i += 1
            while s[i] != '"':              # (IndexError when it is not closed)
                if s[i] == "`":
                    raise Unsure("backquote")
                if s[i] == "\\":
                    if s[i + 1] == "\n":
                        pass
                    elif s[i + 1] in '"\\$`':
                        out.append(s[i + 1])
                    else:
                        out.append(s[i:i + 2])
                    i += 2
                    continue
                j = _expansion(s, i) if s[i] == "$" else None
                if j:
                    static = False
                    out.append(s[i:j])
                    i = j
                else:
                    out.append(s[i])
                    i += 1
            i += 1
        elif c == "\\":
            if s[i + 1] != "\n":
                out.append(s[i + 1])
            i += 2
        elif c == "`":
            raise Unsure("backquote")
        elif c == "$":
            if s[i + 1:i + 2] == '"':
                raise Unsure("$ quoting")
            j = _expansion(s, i)
            static = static and not j
            out.append(s[i:j or i + 1])
            i = j or i + 1
        else:
            if c in "*?[{}~" or (c == "=" and i == start):
                static = False
            out.append(c)
            i += 1
    return Word(start, i, "".join(out), static)


def parse(s):
    """The simple commands of a shell command line, in order. Raises Unsure (or ValueError/IndexError)
    for anything but simple commands joined by && || ; | and newlines, with ordinary redirections."""
    pipeline, piped = 0, False
    cmds = [Command(pipeline)]
    i = 0
    while i < len(s):
        c, two = s[i], s[i:i + 2]
        if c in " \t":
            i += 1
        elif two == "\\\n":
            i += 2
        elif c == "#":
            while i < len(s) and s[i] != "\n":
                i += 1
        elif c == "\n" and piped and not cmds[-1].words and not cmds[-1].redirected:
            i += 1                          # (after `|` the pipeline goes on in the next line)
        elif two in ("&&", "||") or c in ";\n":
            if two == ";;":
                raise Unsure("case")
            pipeline += 1
            piped = False
            cmds.append(Command(pipeline))
            i += 2 if two in ("&&", "||") else 1
        elif c == "|":
            piped = True
            cmds.append(Command(pipeline))
            i += 2 if two == "|&" else 1
        elif c in "<>" or two == "&>":
            if two in ("<<", "<>", "<(", ">("):
                raise Unsure("heredoc or process substitution")
            start = i
            i += 1
            while i < len(s) and s[i] in ">&|":
                i += 1
            while s[i:i + 1] in (" ", "\t") or s[i:i + 2] == "\\\n":
                i += 1 if s[i] != "\\" else 2          # (else a file on the next line would pass for the command)
            target = _read_word(s, i)
            if target.end == i:
                raise Unsure("redirection")
            cmds[-1].redirected = True
            i = cmds[-1].end = target.end
            cmds[-1].start = start if cmds[-1].start is None else cmds[-1].start
        elif c in "&()":
            raise Unsure("background job or subshell")
        else:
            w = _read_word(s, i)
            i = cmds[-1].end = w.end
            cmds[-1].start = w.start if cmds[-1].start is None else cmds[-1].start
            if s[i:i + 1] in ("<", ">") and re.match(r"(\d+|\{\w+\})$", s[w.start:w.end]):
                if w.text not in ("0", "1", "2"):       # loadcap run passes on only these three
                    raise Unsure("extra file descriptor")
                continue
            cmds[-1].words.append(w)
    cmds = [c for c in cmds if c.words or c.redirected]
    for c in cmds:
        if c.words and s[c.words[0].start:c.words[0].end] in SYNTAX:
            raise Unsure("shell syntax")
    return cmds
