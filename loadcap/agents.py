"""`loadcap agents install|uninstall|show`: opt-in agent rules, so coding agents use loadcap on their own.

The rules go between markers, so they can be updated or removed later without touching anything else in
the file:

    <!-- loadcap:begin -->
    ...
    <!-- loadcap:end -->

Before any file is changed a timestamped backup is written next to it (<file>.loadcap-backup-<time>).
Every change is printed.
"""
import hashlib
import os
import re
import shutil
import time

from . import service, system

BEGIN = "<!-- loadcap:begin -->"
END = "<!-- loadcap:end -->"
HERE = os.path.dirname(os.path.abspath(__file__))
RULES = os.path.join(HERE, "agents", "rules.md")
SKILL_SRC = os.path.join(HERE, "agents", "skill", "loadcap")

# name -> (config folder in the home folder, the variable that moves it, the instructions file in it)
TARGETS = {
    "codex": (".codex", "CODEX_HOME", "AGENTS.md"),
    "claude": (".claude", "CLAUDE_CONFIG_DIR", "CLAUDE.md"),
    "gemini": (".gemini", "GEMINI_CLI_HOME", "GEMINI.md"),
}
CURSOR_RULE = os.path.join(".cursor", "rules", "loadcap.mdc")
_BLOCK_RE = re.compile(
    r"\n*" + re.escape(BEGIN) + r"(?:(?!" + re.escape(BEGIN) + r").)*?" + re.escape(END) + r"\n?",
    re.S,
)


def _packaged(path):
    """A packaged text that names the default address, with the one in use here instead."""
    with open(path, encoding="utf-8") as f:
        return f.read().replace("http://127.0.0.1:%d" % service.DEFAULT_PORT, service.url())


def rules_text():
    # (PowerShell hands `-tl:off` behind a `--` on as two words)
    more = "\n- In PowerShell put options with a colon in quotes: `loadcap run -- dotnet build '-tl:off'`." if os.name == "nt" else ""
    return _packaged(RULES).strip() + more + "\n"


def block():
    return "%s\n%s%s\n" % (BEGIN, rules_text(), END)


def config_dir(name):
    """The agent's config folder: where its variable points (as the agent itself does), or the one in ~."""
    folder, var, _ = TARGETS[name]
    if name == "gemini":        # (its variable names the home folder that .gemini is in)
        return os.path.join(os.environ.get(var) or os.path.expanduser("~"), folder)
    return os.environ.get(var) or os.path.join(os.path.expanduser("~"), folder)


def target_path(name):
    return os.path.join(config_dir(name), TARGETS[name][2])


def codex_override():
    """The AGENTS.override.md that Codex reads instead of AGENTS.md, if there is one with text but without the rules, or None."""
    path = os.path.join(config_dir("codex"), "AGENTS.override.md")
    text = _read(path, "replace") or ""
    return path if text.strip() and BEGIN not in text else None


def _note_other_folder(name, say):
    """loadcap 0.2.1 and older wrote to ~/.codex and ~/.claude whatever the variable said."""
    folder, var, file = TARGETS[name]
    other = os.path.join(os.path.expanduser("~"), folder, file)
    if os.path.realpath(other) != os.path.realpath(target_path(name)) and BEGIN in (_read(other, "surrogateescape") or ""):
        say("%s: %s has loadcap rules too; to remove those, run `loadcap agents uninstall --%s` without %s"
            % (name, other, name, var))


def _backup(path, say):
    if not os.path.exists(path):
        return
    bak = "%s.loadcap-backup-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    n = 1
    while os.path.lexists(bak):         # (a link too, or the copy would go where it leads)
        n += 1
        bak = "%s.loadcap-backup-%s-%d" % (path, time.strftime("%Y%m%d-%H%M%S"), n)
    try:
        shutil.copy2(path, bak)
    except OSError:             # (a full disk: half a backup is none)
        if os.path.exists(bak):
            os.remove(bak)
        raise
    say("  backup:  %s" % bak)


def _backups(path):
    """The copies that _backup() has made of a file, the newest first."""
    folder, name = os.path.split(path)
    found = []
    for n in os.listdir(folder) if os.path.isdir(folder) else ():
        m = re.fullmatch(re.escape(name) + r"\.loadcap-backup-(\d{8}-\d{6})(?:-(\d+))?", n)
        if m and os.path.isfile(os.path.join(folder, n)) and not os.path.islink(os.path.join(folder, n)):
            found.append((m.group(1), int(m.group(2) or 1), os.path.join(folder, n)))
    return [bak for _, _, bak in sorted(found, reverse=True)]


def _raw(path):
    """The text with its own line ends, whatever its bytes are, or None when it can't be read."""
    try:
        with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
            return f.read()
    except OSError:
        return None


def drop_same_backups(path, say):
    """After an uninstall: a copy that says exactly what the file says is of no use any more. The others are named."""
    now, other = _raw(path), 0
    for bak in _backups(path):
        try:
            if now is None or _raw(bak) != now:
                other += 1
                continue
            os.remove(bak)
            say("  removed the copy %s: the file is the same again" % bak)
        except OSError:
            other += 1
    if other:
        say("  still there: %s that loadcap made (%s.loadcap-backup-*)" % ("1 copy" if other == 1 else "%d copies" % other, path))


def drop_empty(folder, last):
    """Remove a folder in which nothing is left, and those around it up to `last`, as an install may have made them. One that a
    variable names stays: Codex doesn't start without it."""
    while (folder == last or folder.startswith(os.path.join(last, ""))) and folder not in os.environ.values():
        try:
            os.rmdir(folder)            # (only an empty one goes, and no link)
        except OSError:
            return
        folder = os.path.dirname(folder)


def _read(path, errors="strict"):
    try:
        with open(path, encoding="utf-8", errors=errors) as f:
            return f.read()
    except OSError:
        return None


def _write(path, text, new_mode=0o666, **how):
    """Through a link (to the user's dotfiles), and with the old file's permissions. how: for open()."""
    path = os.path.realpath(path)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existed = os.path.exists(path)
    system.write_whole(path, text, 0o600 if existed else new_mode, like=path if existed else None,
                       **(how or {"errors": "surrogateescape", "newline": system.newline_of(path)}))


def read_only(path):
    """Words for a file that _write() can't replace, or None. It needs the folder of the file behind a link, which may be a
    store of dotfiles that nobody writes to (Nix)."""
    path = os.path.realpath(path)
    folder = os.path.dirname(path)
    while not os.path.exists(folder) and os.path.dirname(folder) != folder:         # (_write makes what is missing)
        folder = os.path.dirname(folder)
    return None if os.access(folder, os.W_OK | os.X_OK) else "%s cannot be changed: %s is read-only" % (path, folder)


def obstacle(name):
    """Why the rules can't be added for this agent, with the file, or None."""
    path = target_path(name)
    if os.path.exists(path) and not os.path.isfile(path):
        return "%s is not a file" % path
    try:
        there = block() in (_read(path) or "") or name == "gemini" and os.path.isdir(extension_dir())
    except ValueError:
        return "%s is not UTF-8 text" % path
    return None if there else read_only(path)


def install_block(path, say=print, label=""):
    """Add or update the rules block in one file. -> 'added' | 'updated' | 'unchanged'."""
    old = _read(path)
    new_block = block()
    m = _BLOCK_RE.search(old) if old is not None else None
    if m is not None:
        new = (old[:m.start()] + "\n\n" if m.start() else "") + new_block + old[m.end():]
        if new == old:
            say("%s: %s already has the current loadcap rules (unchanged)" % (label, path))
            return "unchanged"
        what = "updated"
    else:
        base = (old or "").rstrip("\n")
        new = (base + "\n\n" if base else "") + new_block
        what = "added"
    say("%s: %s the loadcap rules block in %s (%d lines between the markers)"
        % (label, what, path, new_block.count("\n")))
    _backup(path, say)
    _write(path, new)
    return what


def _as_it_was(path):
    """The user's text as it was before install_block(), to the last line end, from the copy made then. None when there is none, or
    the file was changed since."""
    now = _raw(path)
    start, end = now.find(BEGIN), now.find(END) + len(END)
    if now.count(BEGIN) != 1 or now.count(END) != 1 or now[end:].strip("\r\n"):
        return None
    for bak in _backups(path):
        raw = _raw(bak)
        base = (raw or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")        # (as install_block() reads and writes it)
        if raw is not None and BEGIN not in raw and now[:start] == (base + "\n\n" if base else "").replace("\n", system.newline_of(bak)):
            return raw
    return None


def remove_block(path, say=print, label=""):
    old = _read(path, "surrogateescape")        # (what is not UTF-8 in the user's own text stays as it is)
    if old is None or (BEGIN not in old and END not in old):
        say("%s: no loadcap rules in %s (nothing to remove)" % (label, path))
        return "absent"
    m = _BLOCK_RE.search(old)
    if m is None:
        why = "has no complete loadcap rules block"
        if (BEGIN in old) != (END in old):
            why = "has %s without %s" % ((BEGIN, END) if BEGIN in old else (END, BEGIN))
        say("%s: %s %s (nothing removed)" % (label, path, why))
        return "incomplete"
    new, before = _BLOCK_RE.sub("\n", old), _as_it_was(path)      # (`agents show >> FILE` can have added a second one)
    new = new.strip("\n") + "\n" if new.strip() else ""
    if m.group().strip("\n") + "\n" != block() or new and before is None:      # (else it held nothing that would be lost)
        _backup(path, say)
    if before is not None:
        _write(path, before, errors="surrogateescape", newline="")
    elif not new and not os.path.islink(path):
        os.remove(path)
        say("%s: removed %s (it held only loadcap's rules)" % (label, path))
        return "removed"
    else:
        _write(path, new)
    say("%s: removed the loadcap rules block from %s" % (label, path))
    drop_same_backups(path, say)
    return "removed"


def skill_dir():
    return os.path.join(config_dir("claude"), "skills", "loadcap")


# SHA-256 of every SKILL.md that was ever installed, the current one last (a test says so when it changes: add, don't replace)
SKILLS_SHIPPED = (
    "ce242afcab2f943fb21a03858838d50cd253d67a0e6d42d7d5a12071bebebda5",         # 0.1.0 to 0.2.1
    "7a833e454571add7d6b5ce2cd9dbcb08ec851027d4d4ea2a7914262ba0f7843d",         # 0.3.0, 0.4.0
    "2a623a5ace7225757cc20bff69b147d53e29be62dd67af2d5ea5ea65d8e1a45f",         # main before 0.5.0
    "9a07d6110a3af057eb18af05da81cdcf0c74d088160151307c61e304ee8f403d",         # the same, from #86 on
    "55e0405317f2d20627696219414601a6079954b825e8dbf90f7e79adacf977dd",         # the same
    "4513aff6f068e731ae784f39b9284fd92224c669ab2798385b3c72ea34e14664",         # 0.5.0
    "afceaecf352ff8b755917f184dd79b1663f23b853ffc3e32847af016515ae864",
    "8ba2cab3e9cea2c2574b16fb51e8ea37b9e739d1d33fedc4b1d45be2a62baad4",
    "f1618c1aca14aec538d56dbf1c41f9e54e5c98452f736a458002bdb75b1420f9",
    "f8e9145811a5723fb160c3eb9f0645c4c54c763d7d9578c54e7f02bf4f02957a",
    "9871bd9499477e496ba275805487ad17b686e47115db60a3cc381750c4931694",         # 0.6.0
)


def skill_is_ours(folder=None):
    """Is the skill named loadcap exactly one that loadcap has installed, whatever address of this computer it names, or
    the one in use here? Only then is it replaced
    or removed: a user's own, or one with the user's changes, stays."""
    path = os.path.join(folder or skill_dir(), "SKILL.md")
    try:
        text = os.path.isfile(path) and _read(path) or ""
    except ValueError:          # (not UTF-8)
        return False
    default = "http://127.0.0.1:%d" % service.DEFAULT_PORT
    text = re.sub(r"http://(127\.0\.0\.1|localhost):\d+", default, text.replace(service.url(), default))
    return hashlib.sha256(text.encode("utf-8")).hexdigest() in SKILLS_SHIPPED


def skill_is_taken():
    """Is there a skill of the user's own with that name? (A folder without a SKILL.md is no skill, and can get ours.)"""
    dst = skill_dir()
    return os.path.lexists(dst) and (not os.path.isdir(dst) or os.path.lexists(os.path.join(dst, "SKILL.md"))) and not skill_is_ours()


def _skill_link():
    """The skill's folder or file, if it is a link. Who made it, and who else uses the file behind it, nobody can tell: a file of
    loadcap's own (the Cursor rule too) is neither written nor removed through one."""
    return next((p for p in (skill_dir(), os.path.join(skill_dir(), "SKILL.md")) if os.path.islink(p)), None)


def _backup_skill(say):
    # not next to it: every folder in skills/ is a skill of its own
    bak = os.path.join(config_dir("claude"), "loadcap-skill.loadcap-backup-%s" % time.strftime("%Y%m%d-%H%M%S"))
    while os.path.exists(bak):          # (two in one second)
        bak += "-2"
    os.makedirs(bak)
    shutil.copy2(os.path.join(skill_dir(), "SKILL.md"), bak)
    say("  backup:  %s" % bak)


def install_skill(say=print):
    dst, text = skill_dir(), _packaged(os.path.join(SKILL_SRC, "SKILL.md"))
    if skill_is_taken():
        say("claude: %s is not loadcap's own skill, or was changed, so it was left as it is" % dst)
        return
    existed = skill_is_ours()
    if existed and _read(os.path.join(dst, "SKILL.md")) == text:
        say("claude: %s already has the current loadcap skill (unchanged)" % dst)
        return
    if _skill_link():
        say("claude: %s is a link to %s, so the skill there was left as it is" % (_skill_link(), os.path.realpath(_skill_link())))
        return
    if existed:
        _backup_skill(say)
    _write(os.path.join(dst, "SKILL.md"), text)
    say("claude: %s the loadcap skill in %s" % ("updated" if existed else "installed", dst))


def remove_skill(say=print):
    dst = skill_dir()
    if skill_is_taken():
        say("claude: %s is not loadcap's own skill, or was changed, so it was left as it is" % dst)
    elif skill_is_ours() and _skill_link():
        say("claude: %s is a link to %s, so the skill there was left as it is; without the link Claude Code doesn't see it"
            % (_skill_link(), os.path.realpath(_skill_link())))
    elif skill_is_ours():
        os.remove(os.path.join(dst, "SKILL.md"))
        if not os.listdir(dst):         # (files the user has put there stay)
            os.rmdir(dst)
        say("claude: removed the loadcap skill from %s" % dst)
        drop_empty(os.path.dirname(dst), os.path.dirname(dst))
    home = config_dir("claude")
    for n in os.listdir(home) if os.path.isdir(home) else ():       # (_backup_skill's, when they hold nothing but a skill of ours)
        bak = os.path.join(home, n)
        if n.startswith("loadcap-skill.loadcap-backup-") and not os.path.islink(bak) and os.path.isdir(bak) \
                and os.listdir(bak) == ["SKILL.md"] and skill_is_ours(bak):
            shutil.rmtree(bak)
            say("  removed the copy %s: it is an older skill of loadcap's" % bak)


def cursor_rule_text():
    return ("---\ndescription: Run heavy commands through loadcap so parallel agents don't overload this machine\n"
            "alwaysApply: true\n---\n" + rules_text())


def extension_dir():
    """Where Gemini CLI keeps the loadcap extension, which has the rules as its context file."""
    return os.path.join(config_dir("gemini"), "extensions", "loadcap")


def _cursor_link(root, path):
    """Words for a rule that is a link, or in a folder that a link takes out of the project, or None."""
    real = os.path.realpath(path)
    if os.path.islink(path):
        return "%s is a link to %s" % (path, real)
    if not real.startswith(os.path.join(os.path.realpath(root), "")):
        return "%s leads through a link to %s, outside the project" % (path, real)
    return None


def install(names, say=print, skill=True, cursor_dir=None):
    if cursor_dir and not os.path.isdir(cursor_dir):
        raise OSError("cursor: folder not found: %s" % os.path.abspath(cursor_dir))
    for n in names:
        if n == "gemini" and os.path.isdir(extension_dir()):
            say("gemini: the loadcap extension in %s has the rules already (nothing added)" % extension_dir())
            if BEGIN in (_read(target_path(n)) or ""):
                say("gemini: %s has them too; to keep one copy, run `loadcap agents uninstall --gemini`" % target_path(n))
            continue
        install_block(target_path(n), say, label=n)
        if n == "codex" and codex_override():
            say("codex: Codex reads %s instead, so these rules have no effect: copy the output of `loadcap agents show` into it"
                % codex_override())
        if n == "claude" and skill:
            install_skill(say)
        _note_other_folder(n, say)
    if cursor_dir:
        cursor_root, text = os.path.abspath(cursor_dir), cursor_rule_text()
        path = os.path.join(cursor_root, CURSOR_RULE)
        link = _cursor_link(cursor_root, path)
        if link:
            say("cursor: %s, so it was left as it is" % link)
        elif _read(path) == text:
            say("cursor: %s is up to date (unchanged)" % path)
        else:
            say("cursor: %s %s" % ("updated" if os.path.exists(path) else "wrote", path))
            _backup(path, say)
            _write(path, text)
    say("Agents read these files when a session starts: open a new session.")
    undo = ["--" + n for n in names if n != "gemini" or not os.path.isdir(extension_dir())] + (["--cursor " + ('"%s"' if " " in cursor_dir else "%s") % cursor_dir] if cursor_dir else [])
    if undo:
        say("To undo it: loadcap agents uninstall %s" % " ".join(undo))
    if not service.is_default():
        say("The rules name %s, from LOADCAP_* variables in this shell. Your agents need the same variables: "
            "%s." % (service.url(), "set them with `setx NAME value`, then open a new terminal" if system.WINDOWS else "export them in your shell profile"))


def uninstall(names, say=print, cursor_dir=None):
    for n in names:
        if remove_block(target_path(n), say, label=n) == "removed":
            for other in TARGETS:           # (CLAUDE.md is often a link to AGENTS.md)
                if other not in names and os.path.realpath(target_path(other)) == os.path.realpath(target_path(n)):
                    say("%s: %s is the same file, so its rules are gone too" % (other, target_path(other)))
        if n == "claude":
            remove_skill(say)
        drop_empty(config_dir(n), config_dir(n))
        _note_other_folder(n, say)
    if cursor_dir:
        cursor_root = os.path.abspath(cursor_dir)
        path = os.path.join(cursor_root, CURSOR_RULE)
        link = _cursor_link(cursor_root, path)
        if link:
            say("cursor: %s, so it was left as it is" % link)
        elif os.path.exists(path):
            if _read(path, "replace") != cursor_rule_text():
                _backup(path, say)
            os.remove(path)
            say("cursor: removed %s" % path)
            drop_empty(os.path.dirname(path), os.path.join(cursor_root, ".cursor"))
        else:
            say("cursor: no loadcap rules in %s (nothing to remove)" % path)


def detected():
    """Agents whose config folder exists."""
    return [n for n in TARGETS if os.path.isdir(config_dir(n))]
