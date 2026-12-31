"""What a shim (loadcap/shim.sh, `loadcap shims`) puts in front of a call that may be a heavy one.

    python3 -S -E shim.py [-q] [-t] cargo build --release      # -> the words of `/path/loadcap run [-q] ... --`, one per line, or nothing

pre_tool_use.py knows which calls are heavy, or listed in the project's .loadcap.json, and how large they are.
Nothing on stdout means: run it directly. So does any error. It reads nothing from stdin, which is the call's.
"""
import os
import stat
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pre_tool_use as hook  # noqa: E402  (first: see _bytecode_of_apple())
import heavy_programs  # noqa: E402
sys.path.pop(0)


def reads_a_pipe():
    """`ffmpeg ... | ffmpeg ...`: the first would hold its cores and wait for the second one to read, which would wait for cores.
    `[ -p /dev/stdin ]` in the shell can't tell: on macOS all processes share that file, and while another one asks, the answer
    is about its stdin."""
    try:
        return stat.S_ISFIFO(os.fstat(0).st_mode)
    except OSError:         # (closed)
        return False


def front(argv, cwd, quiet=False):
    entry, label = hook.listed(argv, cwd)
    if entry == "never":        # (.loadcap.json, and the user has agreed to it)
        return []
    hit = hook.to_queue(argv, cwd, entry, label)
    exe = hit and hook.find_loadcap()
    st = exe and hook.settings_started()
    if not st:
        return []
    size = hook.lease_size(hit[1], hit[2], st)
    # (inside a job whose tools dropped the variables that shim.sh looks at, `loadcap run` finds the job itself: run_nested.py)
    return hook.front(exe, ["-q"] if quiet else [], hit[:1] + size, st) if size else []


if __name__ == "__main__":
    import signal
    signal.alarm(5)             # (as in the hook: a coordinator that hangs holds up nobody)
    argv, given = sys.argv[1:], []
    while argv[0][:1] == "-":
        given.append(argv.pop(0))
    heavy_programs.TERMINAL = "-t" in given     # (the call's stdin is one: Vitest watches there)
    print("\n".join([] if reads_a_pipe() else front(argv, os.getcwd(), "-q" in given)))
