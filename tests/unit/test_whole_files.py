"""The files that loadcap writes for others are whole or not there: on a full disk, and when two write one at once."""
import errno
import os
import shutil
import sys

import pytest

from hook_tools import put
from loadcap import agent_hooks, agents, install, shims, system

sys.path.insert(0, shims.HOOKS)
import other_agents  # noqa: E402
sys.path.remove(shims.HOOKS)

FULL = "No space left on device"


def fills_up(really_open):
    """open() for a disk with room for the first bytes only."""
    def opened(*args, **kw):
        f = really_open(*args, **kw)
        write = f.write

        def some(text):
            write(text[:20])
            f.flush()
            raise OSError(errno.ENOSPC, FULL)
        f.write = some
        return f
    return opened


def files(folder):
    return sorted(p.name for p in folder.iterdir())


def test_a_full_disk_leaves_the_agents_file_as_it_was_and_the_error_names_it(home, monkeypatch):
    path = home / ".claude" / "settings.json"
    put(path, '{"model": "x"}')
    monkeypatch.setattr(agents, "_backup", lambda *_: None)
    monkeypatch.setattr(system.os, "fdopen", fills_up(os.fdopen))
    with pytest.raises(OSError) as e:
        agent_hooks.install("claude", say=lambda _: None)
    assert FULL in str(e.value) and "settings.json" in str(e.value)
    assert path.read_text() == '{"model": "x"}' and files(path.parent) == ["settings.json"]


def test_half_a_backup_is_not_kept(home, monkeypatch):
    path = home / ".claude" / "settings.json"
    put(path, '{"model": "x"}')

    def copy(_src, dst):
        put(type(path)(dst), '{"mo')
        raise OSError(errno.ENOSPC, FULL)
    monkeypatch.setattr(shutil, "copy2", copy)
    with pytest.raises(OSError):
        agent_hooks.install("claude", say=lambda _: None)
    assert path.read_text() == '{"model": "x"}' and files(path.parent) == ["settings.json"]


def test_two_that_write_a_file_at_once_do_not_take_each_others(tmp_path, monkeypatch):
    path, fdopen, pid = tmp_path / "settings.json", os.fdopen, os.getpid()

    def slow(*args, **kw):          # (another process writes all of it while this one is about to)
        monkeypatch.setattr(system.os, "fdopen", fdopen)
        monkeypatch.setattr(system.os, "getpid", lambda: pid + 1)
        agents._write(str(path), "theirs")
        assert path.read_text() == "theirs"
        return fdopen(*args, **kw)
    monkeypatch.setattr(system.os, "fdopen", slow)
    agents._write(str(path), "ours")
    assert path.read_text() == "ours" and files(tmp_path) == ["settings.json"]


def test_hook_write_can_be_repeated_when_there_is_room_again(home, monkeypatch, capsys):
    monkeypatch.setattr(other_agents, "open", fills_up(open), raising=False)
    monkeypatch.setattr(other_agents, "text", lambda _: "x" * 100)
    assert other_agents.write("cursor") == 1 and FULL in capsys.readouterr().err
    assert not os.path.lexists(other_agents.place("cursor"))
    monkeypatch.setattr(other_agents, "open", open)
    assert other_agents.write("cursor") == 0


def test_the_service_file_that_did_not_fit_is_named(home, monkeypatch):
    path = home / "LaunchAgents" / "x.plist"
    monkeypatch.setattr(system.os, "fdopen", fills_up(os.fdopen))
    with pytest.raises(OSError) as e:
        install._write_if_changed(str(path), "<plist>" * 10)
    assert e.value.filename == str(path) and files(path.parent) == []


@pytest.mark.skipif(system.WINDOWS or os.geteuid() == 0, reason="no folder is closed to this user")
def test_a_folder_that_is_closed_is_told_with_the_name_of_the_file(home):
    """~/Library/LaunchAgents belongs to root on some Macs; the message named a temporary file."""
    path = home / "closed" / "x.plist"
    path.parent.mkdir(mode=0o555)
    with pytest.raises(PermissionError) as e:
        install._write_if_changed(str(path), "<plist>")
    assert e.value.filename == str(path)


@pytest.mark.skipif(system.WINDOWS, reason="no permissions of this kind")
def test_the_service_file_is_never_writable_for_others(home):
    """launchd looks at the permissions too, and a umask of 002 let the group write."""
    path, old = home / "x.plist", os.umask(0)
    try:
        install._write_if_changed(str(path), "<plist>")
    finally:
        os.umask(old)
    assert path.stat().st_mode & 0o777 == 0o644


@pytest.mark.skipif(system.WINDOWS, reason="refused there")
def test_a_shim_that_was_not_finished_is_no_shim(home, monkeypatch):
    """`loadcap shims` and `loadcap doctor` ended with the bare name of the leftover file."""
    monkeypatch.setenv("LOADCAP_HOME", str(home / "lc"))
    put(home / "lc" / "shims" / ".cargo.123", "#!/bin/sh\n%scargo\n" % shims.OURS)
    assert shims.there() == [] and shims.lines() == []
