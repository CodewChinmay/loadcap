"""Which of the user's permission rules keep heavy commands out of the queue, or allow too much, and what to write instead (`loadcap doctor`).

The hook leaves a command alone that such a rule names (permission_rules.py, rules_for): behind `loadcap run` the rule would not
match any more. "Yes, and don't ask again" in Claude Code writes such a rule, and from then on that build never waits."""
import json
import os
import re

from . import project_file

MOST = 3            # rules named in full
ALSO_QUIET = "%s, and with %s where the line has a pipe"
# known without looking into a package.json
TESTS = [[pm, "test"] for pm in ("npm", "pnpm", "yarn")] + [["./gradlew", "build"], ["./mvnw", "package"]]
# A rule for what starts the program, such as `Bash(npx:*)` or `Bash(python3:*)`, names heavy commands and many others: one of the heavy ones.
STARTERS = [(front.split(), example.split()) for front, example in (
    ("npx", "vitest run"), ("bunx", "vitest run"), ("pnpm exec", "vitest run"), ("yarn exec", "vitest run"), ("python3 -m", "pytest"),
    ("python -m", "pytest"), ("uv run", "pytest"), ("uvx", "pytest"), ("poetry run", "pytest"), ("pipenv run", "pytest"), ("pdm run", "pytest"),
    ("bundle exec", "rspec"), ("time", "npm test"), ("env", "CI=1 npm test"), ("bash -c", "'npm test'"), ("sh -c", "'npm test'"))]
ANY = ("time", "env", "bash", "sh")             # (a rule for these behind `loadcap run` would allow any command)


def _heavy_commands(hook, cwd):
    """The well-known heavy commands, the heavy scripts of the project in this folder and what its .loadcap.json lists, as
    lists of words."""
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "agents", "sizes.json"), encoding="utf-8") as f:
        out = [k.split() for k in json.load(f)["sizes"]] + TESTS
    for name in hook._package_scripts(cwd)[1]:
        if _is_heavy(hook, ["npm", "run", name], cwd):
            out += [words for pm in ("npm", "pnpm", "yarn", "bun") for words in ([pm, "run", name], [pm, name])]
    path = project_file.commands.find(cwd)
    try:
        listed = project_file.commands.read(path).commands if path else {}
    except project_file.commands.Ignored:       # (`loadcap run` says why)
        listed = {}
    return out + [name.split() for name in listed if hook.listed(name.split(), cwd)[1]]


def _is_heavy(hook, words, cwd):
    try:
        return bool(hook.heavy(words, cwd))
    except hook.UNREADABLE:
        return False


def _whole_line(hook, rule):
    """The commands of a rule for a whole line, such as `Bash(cd web && cargo build)`, else none."""
    line = rule.line or ""
    try:
        cmds = [[w.text for w in c.words] for c in hook.parse(line)]
    except hook.UNREADABLE:
        return []
    return cmds if len(cmds) > 1 or (len(rule) > 1 and rule[-1] == line) else []


def _names_one(hook, rule, commands, cwd):
    if any(_names_one(hook, hook.Rule(words), commands, cwd) for words in _whole_line(hook, rule)):
        return True
    words = [w for w in rule if w != "*"]
    while words and isinstance(words[0], str) and hook.ASSIGN.match(words[0]):
        words = words[1:]
    if not words:
        return False
    if isinstance(words[0], str) and "*" in words[0]:           # `Bash(*docker*)`, `Bash(dock*)`
        head = words[0].partition("*")[0]
        return any(c[0] in " ".join(rule) or (head and c[0].startswith(head)) for c in commands)
    ways = [words]
    if all(isinstance(w, str) for w in words):
        if _is_heavy(hook, words, cwd):
            return True
        try:
            ways.append(hook.unwrap(words))                     # (`Bash(npx playwright:*)`)
        except hook.UNREADABLE:
            pass
    return any(way and len(way) <= len(c) and hook._same_prefix(way, c) for way in ways for c in commands)


def _starts_one(hook, rule):
    """The heavy command that a rule for `npx`, `python3` and the like keeps out too, as words, or None."""
    words = [w for w in rule if w != "*"]
    if not words or (isinstance(words[0], str) and words[0].startswith("*")):
        return None
    return next((front + example for front, example in STARTERS if len(words) <= len(front) and hook._same_prefix(words, front)), None)


def _instead_of_all(hook, name, rule, exe, heavy):
    """The rule names many commands, so nobody wants all of them behind `loadcap run`: that would ask about the others."""
    if rule.kind == "ask":
        return "Leave it if you want to be asked. Else remove the rule to queue them"
    if heavy[0] in ANY:
        return "To queue them, remove the rule"
    new = [json.dumps([exe, "run"] + q + ["--"] + heavy) if name == "codex" else "Bash(%s run %s-- %s *)" % (hook.quote(exe), "".join(w + " " for w in q), " ".join(heavy))
           for q in ([], ["-q"])]
    return "To queue them, replace the rule with one for each command that you use, this one with " + ALSO_QUIET % tuple(new) + " or a `>`"


def _allows_all(rule, name):
    """`Bash(loadcap run *)`, `Bash(*loadcap run * -- cargo build *)`: can any command stand in place of the first `*`? Codex's
    ["loadcap", "run"] is only how a command begins."""
    if name == "codex":
        words = [w if isinstance(w, (list, tuple)) else [w] for w in rule]
        return any(os.path.basename(str(w)) == "loadcap" for w in words[0]) and "run" in (words[1:2] or [["run"]])[0] and all(
            any(re.match(r"-|[\d.]+$", str(w)) for w in more) for more in words[2:])
    before, star, after = rule.text[len("Bash("):-1].partition("*")
    before = before.rstrip(": ")
    return bool(star) and "--" not in before.split()[:-1] and bool(
        "loadcap" not in before or " -- " in after or re.search(r"loadcap['\"]?( run( -\S+| [\d.]+)*)?$", before))


def _instead(hook, name, rule, exe):
    if name == "codex" and rule == [None]:
        return "loadcap can't tell which commands it names, so it counts for all of them" + (
            ". To queue them, write each pattern as a list of words" if rule.path.endswith(".rules") else "")
    if rule.kind == "ask":      # (nothing else asks always: also for `loadcap run --ram 8 -- ...`, and while loadcap is off)
        return "Leave it if you want to be asked. Else remove the rule to queue it"
    if _whole_line(hook, rule):
        return "To queue it, remove the rule"
    if name == "codex":         # (its patterns are the first words of a command)
        return "To queue it, replace its pattern with " + ALSO_QUIET % tuple(
            "[%s, \"run\"%s, \"--\", %s" % (json.dumps(exe), q, rule.text.strip()[1:].lstrip()) for q in ("", ', "-q"'))
    body = rule.text[len("Bash("):-1]
    rest = body[:-2] if body.endswith((":*", " *")) else body
    if "*" in rest or hook.ASSIGN.match(rest):          # (a variable stays in front of the new line, or goes behind it)
        return "To queue it, remove the rule"
    # (the exact words: with a `*` before the `--` any other command could stand there. At the end it also means "or nothing")
    return "To queue it, replace the rule with " + ALSO_QUIET % tuple(
        "Bash(%s run %s-- %s%s)" % (hook.quote(exe), q, rest, "" if rest == body else " *") for q in ("", "-q ")) + " or a `>`"


def lines(name, hook, cwd=None):
    """-> [words, ...] for the rules of agent `name`. hook: pre_tool_use.py as a module."""
    cwd, out = cwd or os.getcwd(), []
    commands, exe = _heavy_commands(hook, cwd), hook.find_loadcap() or "loadcap"
    exe = hook.git_bash.call(exe) if hook.WINDOWS else exe
    # (`Bash(loadcap:*)` is only one word, and so doesn't say `loadcap run`. `Bash(/opt/homebrew/bin/*)` allows it without a word of it)
    alone = [r for r in hook.RULES[name](cwd) if len(r) == 1 and os.path.basename(str(r[0])) == "loadcap"
             or hook.misses(r, hook.quote(exe) + " run -- ", "")] if name == "claude" else []
    for rule in list(hook.RULES[name](cwd, True)) + alone:
        if rule.kind == "allow" and _allows_all(rule, name):
            exact = '["%s", "run", "--", "cargo", "build"]' % exe if name == "codex" else "Bash(%s run -- cargo build *)" % hook.quote(exe)
            out.append("your rule %s (%s) allows every command: any can stand %s. Write the exact line, such as %s" % (
                rule.text, rule.path, "behind it" if name == "codex" else "in place of its first `*`", exact))
    for_many = []
    for rule in hook.RULES[name](cwd):
        if rule.kind == "deny" or rule == ["*"]:
            continue
        heavy = _starts_one(hook, rule)
        if _names_one(hook, rule, commands, cwd) or (heavy and rule.kind == "sandbox"):
            if rule.kind == "sandbox":
                out.append('"%s" in sandbox.excludedCommands (%s) keeps that command out of the queue. Leave it if the command '
                           'doesn\'t work inside the sandbox. Else remove the entry to queue it' % (rule.text, rule.path))
                continue
            out.append("your rule %s (%s) keeps that command out of the queue. %s" % (rule.text, rule.path, _instead(hook, name, rule, exe)))
        elif heavy:
            for_many.append("your rule %s (%s) keeps heavy commands out of the queue too, such as `%s`. %s" % (
                rule.text, rule.path, " ".join(heavy), _instead_of_all(hook, name, rule, exe, heavy)))
    out += for_many
    more = len(out) - MOST
    return out[:MOST] + (["%d more rule%s like that" % (more, "" if more == 1 else "s")] if more > 0 else [])
