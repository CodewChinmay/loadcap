import hashlib
import os
import re

import pytest

from hook_tools import put
from loadcap import agent_hooks, agents, system


def install(*names, **more):
    """What it says."""
    out = []
    agents.install(list(names), say=out.append, **more)
    return out


def uninstall(*names, **more):
    out = []
    agents.uninstall(list(names), say=out.append, **more)
    return out


def backups(path):
    return sorted(path.parent.glob(path.name + ".loadcap-backup-*"))


def test_install_adds_block_with_markers_and_keeps_existing_text(home):
    p = home / ".codex" / "AGENTS.md"
    put(p, "# My rules\n\nBe nice.\n")
    out = install("codex")
    text = p.read_text()
    assert text.startswith("# My rules\n\nBe nice.\n")
    assert agents.BEGIN in text and agents.END in text and "loadcap run" in text
    assert [b.read_text() for b in backups(p)] == ["# My rules\n\nBe nice.\n"]
    assert any("added" in line and str(p) in line for line in out), out


def test_install_twice_is_unchanged_and_update_replaces_the_block(home):
    install("gemini")
    p = home / ".gemini" / "GEMINI.md"
    first = p.read_text()
    out = install("gemini")
    assert p.read_text() == first and any("unchanged" in line for line in out)
    p.write_text(first.replace("loadcap run", "OLD TEXT", 1) + "\nmine after\n")
    install("gemini")
    t = p.read_text()
    assert t.count(agents.BEGIN) == 1 and "OLD TEXT" not in t and "mine after" in t


def test_uninstall_removes_only_the_block(home):
    p = put(home / ".claude" / "CLAUDE.md", "keep me\n")
    install("claude")
    assert (home / ".claude" / "skills" / "loadcap" / "SKILL.md").exists()
    uninstall("claude")
    assert p.read_text() == "keep me\n"
    assert not (home / ".claude" / "skills" / "loadcap").exists()


def test_uninstall_removes_a_second_copy_too(home):
    """From `loadcap agents show >> CLAUDE.md` behind an install."""
    p = put(home / ".claude" / "CLAUDE.md", "keep me\n")
    install("claude")
    p.write_text(p.read_text() + "\nand me\n" + agents.block() + "\n")
    uninstall("claude")
    assert p.read_text().split("\n") == ["keep me", "", "and me"] + [""]


def test_uninstall_from_a_file_that_is_not_utf8(home):
    """One such byte in one file, and `agents uninstall --all` stopped there, with the rules and hooks of all agents left."""
    p = home / ".codex" / "AGENTS.md"
    install("codex", "claude")
    p.write_bytes(b"caf\xe9\n" + p.read_bytes() + b"th\xe9\n")
    uninstall("codex", "claude")
    assert p.read_bytes().split() == [b"caf\xe9", b"th\xe9"]
    assert not (home / ".claude" / "CLAUDE.md").exists()


def test_uninstall_removes_a_file_that_held_only_the_rules(home):
    p = home / ".codex" / "AGENTS.md"
    install("codex")
    out = uninstall("codex")
    assert not p.exists() and any("removed %s (it held only" % p in line for line in out), out
    real = home / "dotfiles.md"             # (behind a link it stays, empty)
    real.write_text("")
    p.parent.mkdir()                        # (it was made for the rules, and went with them)
    p.symlink_to(real)
    install("codex")
    uninstall("codex")
    assert p.is_symlink() and real.read_text() == ""


@pytest.mark.parametrize("text", [b"mine\n", b"mine", b"\n\nmine\n\n\n", b"", b"\n", b"\xef\xbb\xbfmine\n", b"a\r\nb", b"a\r\nb\nc\n", b"a  \n  \n"])
def test_uninstall_gives_back_the_exact_bytes_and_leaves_no_copies(home, text):
    p = home / ".claude" / "CLAUDE.md"
    p.parent.mkdir()
    p.write_bytes(text)
    install("claude")
    install("claude")
    p.write_bytes(p.read_bytes().replace(b"Put `loadcap run", b"Put  `loadcap run"))       # (rules of another version)
    install("claude")
    uninstall("claude")
    assert p.read_bytes() == text
    assert [b.read_bytes().count(b"Put  `loadcap") for b in backups(p)] == [1]          # (the update's: not the same as the file)
    assert os.listdir(str(p.parent)) and not (p.parent / "skills").exists()


def test_what_was_written_after_the_install_is_kept(home):
    p = put(home / ".codex" / "AGENTS.md", "mine")
    install("codex")
    p.write_text(p.read_text() + "\nnew\n")
    out = uninstall("codex")
    assert p.read_text() == "mine\n\nnew\n" and len(backups(p)) == 2
    assert any("2 copies that loadcap made" in line for line in out), out


def test_nothing_is_left_of_agents_and_projects_that_had_nothing(home, tmp_path):
    """Before, an empty ~/.gemini made `loadcap init` offer to set up Gemini CLI, and each file of ours left a copy behind."""
    proj = tmp_path / "proj"
    proj.mkdir()
    install("codex", "claude", "gemini", cursor_dir=str(proj))
    for n in agent_hooks.AGENTS:
        agent_hooks.install(n, say=lambda *_: None)
    old = home / ".claude" / "loadcap-skill.loadcap-backup-20261201-101010"
    put(old / "SKILL.md", (home / ".claude" / "skills" / "loadcap" / "SKILL.md").read_text())
    uninstall("codex", "claude", "gemini", cursor_dir=str(proj))
    for n in agent_hooks.AGENTS:
        agent_hooks.uninstall(n, say=lambda *_: None)
    assert os.listdir(str(proj)) == [] and [n for n in (".codex", ".claude", ".gemini") if (home / n).exists()] == []


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs a file that can't be read")
def test_a_copy_that_cannot_be_read_does_not_stop_the_uninstall(home):
    p = put(home / ".codex" / "AGENTS.md", "")
    install("codex")
    backups(p)[0].chmod(0)
    out = uninstall("codex")
    assert not p.exists() and len(backups(p)) == 1, out


def test_a_folder_that_a_variable_names_stays(home, monkeypatch):
    """Codex doesn't start when CODEX_HOME is not there."""
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    install("codex")
    uninstall("codex")
    assert os.listdir(str(home / "codex")) == []


def test_windows_line_ends_stay(home):
    p = home / ".codex" / "AGENTS.md"
    p.parent.mkdir()
    p.write_bytes(b"My rules\r\n\r\n- one  \r\n")
    install("codex")
    assert p.read_bytes().startswith(b"My rules\r\n\r\n- one  \r\n\r\n<!--") and b"\n" not in p.read_bytes().replace(b"\r\n", b"")
    uninstall("codex")
    assert p.read_bytes() == b"My rules\r\n\r\n- one  \r\n"


@pytest.mark.parametrize("original, why", [("%s\nold rules\n\nMY OWN NOTES\n" % agents.BEGIN, agents.END),
                                           ("%s\nMY OWN NOTES\n%s\n" % (agents.END, agents.BEGIN), "")])
def test_markers_that_are_no_pair_are_no_block(home, original, why):
    p = put(home / ".codex" / "AGENTS.md", original)
    out = uninstall("codex")
    assert p.read_text() == original and not backups(p)
    assert any("nothing removed" in line and why in line for line in out), out
    install("codex")
    text = p.read_text()
    assert text.count(agents.BEGIN) == 2 and text.count(agents.END) == 1 + original.count(agents.END) and "MY OWN NOTES" in text
    uninstall("codex")
    assert p.read_text() == original and len(backups(p)) == 1      # (the install's says the same as the file: gone)


def test_cursor_rule_is_written_into_the_project(home, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    install(cursor_dir=str(proj))
    rule = proj / ".cursor" / "rules" / "loadcap.mdc"
    assert rule.exists() and rule.read_text().startswith("---\n") and "alwaysApply: true" in rule.read_text()
    uninstall(cursor_dir=str(proj))
    assert not rule.exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a right of their own on Windows")
def test_a_link_beside_the_file_is_not_written_through(home, tmp_path):
    """A project that somebody else wrote can hold one, with the name of the file that is written first."""
    mine, rules, hooks = tmp_path / "mine.txt", tmp_path / "proj" / ".cursor" / "rules", home / ".codex" / "hooks.json"
    mine.write_text("mine")
    rules.mkdir(parents=True)
    hooks.parent.mkdir(exist_ok=True)
    for path in (rules / "loadcap.mdc", hooks):
        (path.parent / (".%s.loadcap-%d" % (path.name, os.getpid()))).symlink_to(mine)
    install(cursor_dir=str(tmp_path / "proj"))
    agent_hooks.install("codex", say=lambda *_: None)
    assert mine.read_text() == "mine"
    for path in (rules / "loadcap.mdc", hooks):
        assert "loadcap" in path.read_text() and not path.is_symlink()


def test_cursor_install_refuses_missing_folder_before_writing_anything(home, tmp_path):
    missing = tmp_path / "shpo"
    with pytest.raises(OSError, match="folder not found"):
        install("codex", cursor_dir=str(missing))
    assert not missing.exists()
    assert not (home / ".codex" / "AGENTS.md").exists()


def test_cursor_uninstall_reports_when_nothing_to_remove(home, tmp_path):
    missing = tmp_path / "shpo"
    out = uninstall(cursor_dir=str(missing))
    expected = str(missing / ".cursor" / "rules" / "loadcap.mdc")
    assert any("no loadcap rules" in line and "nothing to remove" in line and expected in line for line in out), out


def test_detected_lists_agents_with_a_config_folder(home):
    assert agents.detected() == []
    (home / ".codex").mkdir()
    assert agents.detected() == ["codex"]


def test_only_on_windows_the_rules_tell_of_options_that_powershell_cuts_in_two(home):
    install("codex")
    assert ("'-tl:off'" in (home / ".codex" / "AGENTS.md").read_text()) is (os.name == "nt")


def test_rules_and_skill_follow_the_agents_config_folder(home, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(home / "cx"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "cc"))
    install("codex", "claude")
    assert agents.BEGIN in (home / "cx" / "AGENTS.md").read_text() and agents.BEGIN in (home / "cc" / "CLAUDE.md").read_text()
    assert (home / "cc" / "skills" / "loadcap" / "SKILL.md").exists()
    assert not (home / ".codex").exists() and not (home / ".claude").exists()
    assert agents.detected() == ["codex", "claude"]
    uninstall("codex", "claude")
    assert not (home / "cx" / "AGENTS.md").exists() and not (home / "cc" / "skills" / "loadcap").exists()


def test_rules_left_in_the_default_folder_are_pointed_out(home, monkeypatch):
    install("codex")          # what 0.2.1 did whatever CODEX_HOME said
    monkeypatch.setenv("CODEX_HOME", str(home / "cx"))
    out = uninstall("codex")
    assert any(str(home / ".codex" / "AGENTS.md") in line and "without CODEX_HOME" in line for line in out), out


def test_rules_and_skill_name_the_port_in_use(home, monkeypatch):
    skill = home / ".claude" / "skills" / "loadcap" / "SKILL.md"
    for port in ("7811", "7777"):
        monkeypatch.setenv("LOADCAP_PORT", port)
        install("claude")
        for text in ((home / ".claude" / "CLAUDE.md").read_text(), skill.read_text(), agents.block()):
            assert "http://127.0.0.1:%s" % port in text and text.count("http://127.0.0.1:") == 1


@pytest.mark.parametrize("url,still_set", [("http://localhost:7801", True), ("http://localhost:7801", False), ("https://box.example/lc", True)])
def test_the_skill_is_known_again_whatever_address_was_put_in(home, monkeypatch, url, still_set):
    monkeypatch.setenv("LOADCAP_URL", url)
    install("claude")
    skill = home / ".claude" / "skills" / "loadcap" / "SKILL.md"
    assert url in skill.read_text()
    out = install("claude")
    assert any("skill (unchanged)" in line for line in out), out
    if not still_set:
        monkeypatch.delenv("LOADCAP_URL")
    out = uninstall("claude")
    assert not skill.exists(), out


def test_a_skill_backup_is_not_a_second_skill(home, monkeypatch):
    install("claude")
    skills = home / ".claude" / "skills"
    out = install("claude")
    assert any("skill (unchanged)" in line for line in out) and not any("backup: " in line for line in out), out
    older = "an older version for http://127.0.0.1:%s\n"
    monkeypatch.setattr(agents, "SKILLS_SHIPPED", agents.SKILLS_SHIPPED + (hashlib.sha256((older % 7777).encode()).hexdigest(),))
    (skills / "loadcap" / "SKILL.md").write_text(older % 7811)
    install("claude")
    assert os.listdir(skills) == ["loadcap"]
    assert [(b / "SKILL.md").read_text() for b in backups(home / ".claude" / "loadcap-skill")] == [older % 7811]


def test_a_skill_of_the_users_own_with_that_name_is_left_alone(home):
    skill = home / ".claude" / "skills" / "loadcap"
    put(skill / "SKILL.md", "---\nname: loadcap\n---\nMy workflow with loadcap run, to inspect /leases.\nmy own notes\n")
    (skill / "notes.txt").write_text("mine")
    out = install("claude")
    assert any("not loadcap's own skill" in x for x in out)
    out = uninstall("claude")
    assert any("not loadcap's own skill" in x for x in out)
    assert {p.name: p.read_text()[-5:] for p in skill.iterdir()} == {"SKILL.md": "otes\n", "notes.txt": "mine"}
    # next to loadcap's own, the user's files stay as well
    (skill / "SKILL.md").unlink()
    install("claude")
    assert len(list(skill.iterdir())) == 2
    uninstall("claude")
    assert [p.name for p in skill.iterdir()] == ["notes.txt"]
    # loadcap's, with a line of the user's
    install("claude")
    with open(skill / "SKILL.md", "a") as f:
        f.write("a line of mine")
    install("claude")
    uninstall("claude")
    assert (skill / "SKILL.md").read_text().endswith("a line of mine")


def test_every_skill_that_was_shipped_is_known():
    with open(os.path.join(agents.SKILL_SRC, "SKILL.md"), "rb") as f:
        assert hashlib.sha256(f.read().replace(b"\r\n", b"\n")).hexdigest() == agents.SKILLS_SHIPPED[-1], "add the new one there"


def test_the_skill_in_the_folder_where_other_tools_look_is_the_same():
    """skills/ at the top is where the Gemini CLI extension, `gh skill`, `npx skills` and skill directories look. Copy it again after a change."""
    root = os.path.dirname(os.path.dirname(os.path.abspath(agents.__file__)))
    if not os.path.isfile(os.path.join(root, "gemini-extension.json")):
        pytest.skip("not a checkout")
    assert os.listdir(os.path.join(root, "skills")) == ["loadcap"]      # (not the setup skill, which only a plugin can use)
    with open(os.path.join(root, "skills", "loadcap", "SKILL.md"), encoding="utf-8") as f, \
            open(os.path.join(agents.SKILL_SRC, "SKILL.md"), encoding="utf-8") as g:
        assert f.read() == g.read()


@pytest.mark.parametrize("file", [agents.RULES, os.path.join(agents.SKILL_SRC, "SKILL.md")])
def test_what_the_agents_read_holds_on_windows_too(file):
    with open(file, encoding="utf-8") as f:
        text = f.read()
    assert '"gave up after waiting"' in text        # (PowerShell makes 1 of exit code 75: there only the words tell)
    assert re.search(r"-- timeout 300 [^`]+`\s+\(not in PowerShell and cmd", text)
    assert "`loadcap fan quiet|full` (not on Windows)" in text or "quiet fans (Mac)" in text


def test_a_link_to_the_users_dotfiles_stays_one(home):
    real, link = home / "dotfiles.md", home / ".codex" / "AGENTS.md"
    real.write_text("mine\n")
    link.parent.mkdir()
    link.symlink_to(real)
    install("codex")
    assert link.is_symlink() and agents.BEGIN in real.read_text() and real.read_text().startswith("mine\n")
    uninstall("codex")
    assert link.is_symlink() and real.read_text() == "mine\n"


def test_uninstall_says_when_another_agent_reads_the_same_file(home):
    p, link = put(home / ".codex" / "AGENTS.md", "mine\n"), home / ".claude" / "CLAUDE.md"
    link.parent.mkdir()
    link.symlink_to(p)
    for names, told in ((["claude"], True), (["claude", "codex"], False)):
        install("codex", "claude")
        out = uninstall(*names)
        assert p.read_text() == "mine\n" and any("codex: %s is the same file" % p in line for line in out) == told, out


def test_the_plugins_setup_skill_is_started_by_the_person_only():
    folder = os.path.join(os.path.dirname(agents.SKILL_SRC), "setup")
    with open(os.path.join(folder, "SKILL.md"), encoding="utf-8") as f:
        text = f.read()
    with open(os.path.join(folder, "agents", "openai.yaml"), encoding="utf-8") as f:
        assert "allow_implicit_invocation: false" in f.read()
    assert "\ndisable-model-invocation: true\n" in text.split("---")[1] and "allowed-tools" not in text
    # the plugin directory wants install commands in the README, and refuses them where a plugin runs them by itself
    assert not re.search(r"(brew|pipx|uv tool|pip) install", text)
    with open(os.path.join(folder, "..", "..", "README.md"), encoding="utf-8") as f:
        assert re.search(r"## Install\n[\s\S]*brew install [\s\S]*pipx install [\s\S]*uv tool install [\s\S]*loadcap init", f.read())


def test_install_says_how_to_undo_it(home, tmp_path):
    out = install("codex", "claude", cursor_dir=str(tmp_path))
    assert "To undo it: loadcap agents uninstall --codex --claude --cursor %s" % tmp_path in out
    (tmp_path / "my app").mkdir()
    out = install(cursor_dir=str(tmp_path / "my app"))
    assert 'To undo it: loadcap agents uninstall --cursor "%s"' % (tmp_path / "my app") in out
    (home / ".gemini" / "extensions" / "loadcap").mkdir(parents=True)
    out = install("gemini")          # (nothing was added)
    assert not any("To undo it" in line for line in out)


@pytest.mark.parametrize("action", ["install", "uninstall"])
def test_without_a_name_the_line_for_the_agents_here_is_shown(home, capsys, action):
    from loadcap import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["agents", action])
    assert e.value.code == 2 and "machine: none\n" in capsys.readouterr().err
    (home / ".codex").mkdir()
    (home / ".claude").mkdir()
    with pytest.raises(SystemExit):
        cli.main(["agents", action])
    assert "for those: loadcap agents %s --codex --claude\n" % action in capsys.readouterr().err


@pytest.mark.parametrize("windows, words", [(True, "set them with `setx NAME value`, then open a new terminal."), (False, "export them in your shell profile.")])
def test_install_says_how_agents_get_the_variables_of_this_shell(home, monkeypatch, windows, words):
    monkeypatch.setattr(system, "WINDOWS", windows)
    assert install("codex")[-1].endswith("Your agents need the same variables: " + words)


def test_uninstall_leaves_the_source_of_a_linked_claude_skill(home):
    source = home / "shared" / "loadcap"
    source.mkdir(parents=True)
    skill = source / "SKILL.md"
    with open(os.path.join(agents.SKILL_SRC, "SKILL.md"), encoding="utf-8") as f:
        original = f.read()
    skill.write_text(original, encoding="utf-8")
    link = home / ".claude" / "skills" / "loadcap"
    link.parent.mkdir(parents=True)
    link.symlink_to(source, target_is_directory=True)
    uninstall("claude")
    assert skill.read_text(encoding="utf-8") == original


def test_cursor_undo_keeps_the_source_of_a_linked_rule(home):
    source = home / "shared.mdc"
    source.write_text("My project rule\n")
    link = home / agents.CURSOR_RULE
    link.parent.mkdir(parents=True)
    link.symlink_to(source)
    install(cursor_dir=str(home))
    uninstall(cursor_dir=str(home))
    assert source.read_text() == "My project rule\n"
    assert link.is_symlink()


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_install_preserves_private_dotfile_mode(home):
    source = home / "private.md"
    source.write_text("My notes\n")
    source.chmod(0o600)
    link = home / ".codex" / "AGENTS.md"
    link.parent.mkdir()
    link.symlink_to(source)
    previous = os.umask(0o022)
    try:
        install("codex")
    finally:
        os.umask(previous)
    assert source.stat().st_mode & 0o777 == 0o600


def test_gemini_rules_use_the_same_home_as_the_extension(home, monkeypatch):
    custom = home / "second"
    monkeypatch.setenv("GEMINI_CLI_HOME", str(custom))
    install("gemini")
    assert (custom / ".gemini" / "GEMINI.md").is_file()
    assert not (home / ".gemini" / "GEMINI.md").exists()


def test_a_linked_skill_or_rule_is_neither_written_nor_removed(home):
    """Who made the link, and who else uses the file behind it, nobody can tell (`npx skills add` links skills like that)."""
    old = home / "shared" / "loadcap"
    old.mkdir(parents=True)
    with open(os.path.join(agents.SKILL_SRC, "SKILL.md"), encoding="utf-8") as f:
        text = f.read()
    (old / "SKILL.md").write_text(text.replace(":7777", ":7001"), encoding="utf-8")      # (ours, for another port)
    (home / ".claude" / "skills").mkdir(parents=True)
    (home / ".claude" / "skills" / "loadcap").symlink_to(old, target_is_directory=True)
    assert "%s is a link to %s" % (os.path.join("skills", "loadcap"), os.path.realpath(str(old))) in "\n".join(install("claude"))
    uninstall("claude")
    assert (old / "SKILL.md").read_text(encoding="utf-8") == text.replace(":7777", ":7001")
    rule = home / agents.CURSOR_RULE
    rule.parent.mkdir(parents=True)
    rule.symlink_to(home / "gone.mdc")
    assert any("is a link to" in line for line in install(cursor_dir=str(home)))
    assert rule.is_symlink() and not (home / "gone.mdc").exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a right of their own on Windows")
def test_only_the_named_files_are_written(home, tmp_path):
    mine = tmp_path / "mine.txt"
    mine.write_text("mine")
    rule, hooks = tmp_path / "proj" / agents.CURSOR_RULE, home / ".codex" / "hooks.json"
    for path in (rule, hooks):
        path.parent.mkdir(parents=True)
        (path.parent / (".%s.loadcap-%d" % (path.name, os.getpid()))).symlink_to(mine)        # (system.write_whole)
    agents.install([], cursor_dir=str(tmp_path / "proj"))
    agent_hooks.install("codex")
    assert mine.read_text() == "mine"
    for path in (rule, hooks):
        assert "loadcap" in path.read_text() and not path.is_symlink()
        assert os.listdir(path.parent) == [path.name]


@pytest.mark.skipif(os.name == "nt", reason="links need a right of their own on Windows")
def test_a_backup_is_a_new_file(home, tmp_path, monkeypatch):
    monkeypatch.setattr(agents.time, "strftime", lambda *_: "20270102-120000")
    rule = tmp_path / "proj" / agents.CURSOR_RULE
    rule.parent.mkdir(parents=True)
    rule.write_text("old rule")
    first = rule.parent / "loadcap.mdc.loadcap-backup-20270102-120000"
    first.symlink_to(tmp_path / "gone.txt")
    agents.install([], cursor_dir=str(tmp_path / "proj"))
    assert not (tmp_path / "gone.txt").exists()
    assert (rule.parent / (first.name + "-2")).read_text() == "old rule"


@pytest.mark.skipif(os.name == "nt", reason="links need a right of their own on Windows")
@pytest.mark.parametrize("folder", [".cursor", os.path.join(".cursor", "rules")])
def test_a_cursor_folder_outside_the_project_is_left_alone(home, tmp_path, capsys, folder):
    proj, outside = tmp_path / "proj", tmp_path / "outside"
    rule = outside / os.path.relpath(agents.CURSOR_RULE, folder)
    rule.parent.mkdir(parents=True)
    rule.write_text("mine")
    (proj / folder).parent.mkdir(parents=True)
    (proj / folder).symlink_to(outside, target_is_directory=True)
    for change in (agents.install, agents.uninstall):
        change([], cursor_dir=str(proj))
        assert "outside the project, so it was left as it is" in capsys.readouterr().out
        assert os.listdir(rule.parent) == [rule.name] and rule.read_text() == "mine"


@pytest.mark.skipif(os.name == "nt", reason="links need a right of their own on Windows")
def test_a_cursor_folder_linked_inside_the_project_gets_the_rule(home, tmp_path):
    proj = tmp_path / "proj"
    (proj / "shared").mkdir(parents=True)
    (proj / ".cursor").symlink_to("shared", target_is_directory=True)
    (tmp_path / "way").symlink_to(proj, target_is_directory=True)       # (the project itself may be named through a link)
    agents.install([], cursor_dir=str(tmp_path / "way"))
    assert (proj / "shared" / "rules" / "loadcap.mdc").read_text() == agents.cursor_rule_text()
    agents.uninstall([], cursor_dir=str(tmp_path / "way"))
    assert not (proj / "shared" / "rules" / "loadcap.mdc").exists()


@pytest.mark.skipif(os.name == "nt", reason="links need a right of their own on Windows")
def test_install_and_uninstall_mean_the_same_folder(home, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (tmp_path / "other" / "sub").mkdir(parents=True)
    (proj / "way").symlink_to(tmp_path / "other" / "sub", target_is_directory=True)
    named = os.path.join(str(proj), "way", os.pardir)
    agents.install([], cursor_dir=named)
    assert (proj / agents.CURSOR_RULE).exists()
    agents.uninstall([], cursor_dir=named)
    assert not (proj / agents.CURSOR_RULE).exists()
