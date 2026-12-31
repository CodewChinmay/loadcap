"""The hook for Codex on Windows, in each shell that it is started by. (Claude Code's: test_windows_hook.py and test_powershell_real.py.)
Nothing here measures the processor, so these tests run beside others and not with test_windows.py, which has a computer for itself."""
import json
import os
import shutil
import subprocess
import time

import pytest

if os.name != "nt":
    pytest.skip("Windows only", allow_module_level=True)

from test_powershell_real import LOADCAP, env as hook_env, hook, ps, tools  # noqa: E402,F401  (hook_env and tools: fixtures)
from test_windows import PY, ROOT, coordinator  # noqa: E402,F401  (coordinator: a fixture)
from windows_tree import run as run_tree  # noqa: E402

GIT_BASH = os.path.join(os.environ.get("ProgramFiles", "C:\\Program Files"), "Git", "bin", "bash.exe")
needs_loadcap = pytest.mark.skipif(not LOADCAP, reason="loadcap is not installed here as a command")
# How Codex starts a hook: codex-rs/hooks/src/engine/command_runner.rs, build_command()
HOOK_SHELLS = {
    "cmd": lambda line: 'cmd.exe /C "%s"' % line,
    "powershell": lambda line: ["powershell", "-NoProfile", "-Command", line + "\nif ($?) { exit 0 }\nif ($LASTEXITCODE) { exit $LASTEXITCODE }\nexit 1"],
    "pwsh": lambda line: ["pwsh"] + HOOK_SHELLS["powershell"](line)[1:],
}
# ... and a command: codex-rs/core/src/shell.rs, derive_exec_args(), and shell-command/src/powershell.rs
UTF8 = "try { [Console]::OutputEncoding=[System.Text.Encoding]::UTF8 } catch {}\n"
COMMAND_SHELLS = {
    "powershell": lambda line: ["powershell", "-NoProfile", "-Command", UTF8 + line],
    "pwsh": lambda line: ["pwsh", "-NoProfile", "-Command", UTF8 + line],
    "cmd": lambda line: ["cmd", "/c", line],
    "bash": lambda line: [GIT_BASH, "-c", line],
}


def there(shell):
    if not (os.path.isfile(GIT_BASH) if shell == "bash" else shutil.which(shell)):
        pytest.skip("no %s here" % shell)


@pytest.fixture
def codex(hook_env, tools, home, monkeypatch):                                      # noqa: F811
    """What Codex hands to its hooks and commands, with loadcap on the PATH."""
    env = dict(hook_env, PATH=hook_env["PATH"] + os.pathsep + os.path.dirname(LOADCAP), PSExecutionPolicyPreference="Bypass")
    monkeypatch.setenv("PATH", env["PATH"])
    (tools / "mvn").write_bytes(b'#!/bin/sh\nexec "$(dirname "$0")/args.exe" "$@"\n')       # (the one that Git Bash takes)
    (home / ".codex").mkdir()
    return env


@pytest.fixture(scope="module")
def spaced(tmp_path_factory):
    """A Python and the hook in folders with a space."""
    here = tmp_path_factory.mktemp("J Doe (x)")
    subprocess.run([PY, "-m", "venv", "--without-pip", str(here / "venv")], check=True, timeout=120)
    shutil.copytree(os.path.join(ROOT, "loadcap", "agents"), str(here / "my agents"))
    return str(here / "venv" / "Scripts" / "python.exe"), str(here / "my agents" / "hooks" / "pre_tool_use.py")


def ask_hook(shell, env, command, cwd):
    from loadcap import agent_hooks
    event = {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd), "permission_mode": "default"}
    p = run_tree(HOOK_SHELLS[shell](agent_hooks.handler("codex", 3)["command"]), input=json.dumps(event).encode(), env=env, cwd=str(cwd),
                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
    return p.returncode, p.stdout, p.stderr


@needs_loadcap
@pytest.mark.parametrize("shell", sorted(HOOK_SHELLS))
def test_codex_starts_the_hook_through_a_shell(codex, spaced, tmp_path, monkeypatch, shell):
    from loadcap import agent_hooks
    there(shell)
    monkeypatch.setattr(agent_hooks.sys, "executable", spaced[0])
    monkeypatch.setattr(agent_hooks, "SCRIPT", spaced[1])
    t0 = time.time()
    rc, out, err = ask_hook(shell, codex, "cargo build 'a b'", tmp_path)
    print("%s: the hook took %.1f s" % (shell, time.time() - t0))
    assert (rc, err) == (0, b"") and out, (rc, out, err)
    got = json.loads(out.decode())["hookSpecificOutput"]
    assert got["permissionDecision"] == "allow" and got["updatedInput"]["command"] == "loadcap run -- cargo build 'a b'"
    assert ask_hook(shell, codex, "git status", tmp_path) == (0, b"", b"")
    monkeypatch.setattr(agent_hooks, "SCRIPT", str(tmp_path / "gone" / "pre_tool_use.py"))
    assert ask_hook(shell, codex, "cargo build", tmp_path) == (0, b"", b"")         # (2 would block the command)
    monkeypatch.setattr(agent_hooks.sys, "executable", str(tmp_path / "gone" / "python.exe"))
    assert ask_hook(shell, codex, "cargo build", tmp_path)[0] not in (0, 2)


@needs_loadcap
@pytest.mark.parametrize("shell", sorted(COMMAND_SHELLS))
@pytest.mark.parametrize("line", [
    "cargo build", "cargo build 'a b' \"c d\" exit3", "cargo build --name='a b' /p:X=1 ..\\x a/b", "cd sub; cargo test", "cd ..; cargo test; cargo build",
    "cargo build | Select-Object -Last 1", "cargo build > out.txt", "git --version\ncargo test -j 4", "git --version && cargo build && git --version",
    "cargo build exit1 || cargo test", "mvn package -DskipTests", "mvn.cmd test", ".\\gradlew.bat build", "cmake --build \"C:\\a b\\c\"",
])
def test_codex_a_changed_line_does_the_same_in_every_shell(codex, tools, tmp_path, shell, line):      # noqa: F811
    """Codex does not tell the hook which shell the model has asked for."""
    there(shell)
    folder = tmp_path / "work"

    def fresh():
        shutil.rmtree(str(folder), ignore_errors=True)
        (folder / "sub").mkdir(parents=True)
        for d in (folder, folder / "sub"):
            (d / "gradlew.bat").write_text('@"%s" %%*\r\n' % (tools / "args.exe"))
    fresh()
    new = ps.rewrite(line, str(folder), hook, "codex", env={})
    if new is None and ("&&" in line or "||" in line) and not ps.is_seven():
        pytest.skip("PowerShell 7 is not here, so the hook leaves && alone")
    assert new and "loadcap run" in new

    def does(text):
        fresh()
        p = run_tree(COMMAND_SHELLS[shell](text), cwd=str(folder), env=codex, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        files = {str(f.relative_to(folder)): f.read_bytes() for f in folder.rglob("*") if f.is_file() and f.name != "gradlew.bat"}
        return p.returncode, p.stdout, files, p.stderr
    before, after = does(line), does(new)
    assert after[:3] == before[:3], (new, before, after)


@pytest.mark.parametrize("shell", sorted(COMMAND_SHELLS))
def test_codex_the_memory_arrives_with_a_point_where_a_comma_is_the_custom(codex, tools, tmp_path, shell):     # noqa: F811
    there(shell)
    german = "[System.Threading.Thread]::CurrentThread.CurrentCulture = 'de-DE'; " if shell in ("powershell", "pwsh") else ""
    p = run_tree(COMMAND_SHELLS[shell](german + "args.exe --approx-cpu 4 --approx-ram=3.5"), cwd=str(tmp_path), env=codex,
                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=60)
    assert p.stdout.split() == [b"[--approx-cpu]", b"[4]", b"[--approx-ram=3.5]"]


@needs_loadcap
def test_doctor_tries_codexs_hook(codex, coordinator, home, monkeypatch):      # noqa: F811
    from loadcap import agent_hooks, check
    for k in ("LOADCAP_PORT", "LOADCAP_HOME"):
        monkeypatch.setenv(k, codex[k])
    monkeypatch.setenv("LOADCAP_URL", coordinator.url)
    agent_hooks.install("codex", say=lambda *_: None)
    state, words = check.agent("codex")
    assert state == check.TODO and words.startswith("the hook works, but Codex skips it until you trust it"), words
    (home / ".codex" / "config.toml").write_text('[windows]\nsandbox = "elevated"\n')
    assert check.agent("codex")[0] == check.NOTE
