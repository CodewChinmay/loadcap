"""By hand: the hook in the real Claude Code, without a login and without a model.

    python tests/claude_code.py                   # with the `claude` in PATH
    python tests/claude_code.py --need Bash PowerShell

A small server on 127.0.0.1 takes the model's place: it answers that Claude Code should run `npm run build` in one of its shells.
Claude Code then calls the hook as it always does. Checked for each shell that it offers: the build ran in the queue and Claude Code
got its output, and a rule given with --disallowedTools still stops it. On Windows that is Git Bash and PowerShell
(.github/workflows/windows-agent.yml). Claude Code, loadcap and the project all have folders of their own that are deleted afterwards."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from instance import Instance  # noqa: E402

LINE, SAYS = "npm run build", "this-was-built"


class Model(BaseHTTPRequestHandler):
    """The Messages API, as far as Claude Code needs it here. The class keeps what it saw."""
    tool, offered, results = None, set(), []

    def log_message(self, *_a):
        pass

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def do_GET(self):
        self.send_error(404)

    def do_POST(self):
        asked = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if "count_tokens" in self.path:
            return self.reply(json.dumps({"input_tokens": 10}), "application/json")
        if "/v1/messages" not in self.path:
            return self.send_error(404)
        names = {t.get("name") for t in asked.get("tools") or []}
        last = asked["messages"][-1]["content"]
        results = [b for b in last if b.get("type") == "tool_result"] if isinstance(last, list) else []
        Model.offered |= names
        Model.results += [json.dumps(b.get("content"), ensure_ascii=False) for b in results]
        if Model.tool in names and not any(b.get("type") == "tool_result" for m in asked["messages"] if isinstance(m["content"], list) for b in m["content"]):
            block = {"type": "tool_use", "id": "toolu_1", "name": Model.tool, "input": {}}
            delta, stop = {"type": "input_json_delta", "partial_json": json.dumps({"command": LINE, "description": "Build"})}, "tool_use"
        else:
            block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "Done."}, "end_turn"
        message = {"id": "msg_1", "type": "message", "role": "assistant", "model": asked.get("model"), "content": [], "stop_reason": None, "stop_sequence": None,
                   "usage": {"input_tokens": 10, "output_tokens": 1}}
        if not asked.get("stream"):
            return self.reply(json.dumps(dict(message, content=[{"type": "text", "text": "Done."}], stop_reason="end_turn")), "application/json")
        events = [{"type": "message_start", "message": message}, {"type": "content_block_start", "index": 0, "content_block": block},
                  {"type": "content_block_delta", "index": 0, "delta": delta}, {"type": "content_block_stop", "index": 0},
                  {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 5}}, {"type": "message_stop"}]
        self.reply("".join("event: %s\ndata: %s\n\n" % (e["type"], json.dumps(e)) for e in events), "text/event-stream")

    def reply(self, text, kind):
        data = text.encode()
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def jobs(inst):
    with urllib.request.urlopen(inst.url + "/jobs", timeout=10) as r:
        found = json.load(r)
    return found if isinstance(found, list) else found["jobs"]


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--need", nargs="*", default=["Bash"], metavar="TOOL", help="fail when Claude Code doesn't offer this shell (default: Bash)")
    ap.add_argument("--claude", default=shutil.which("claude"), help="the program (default: the one in PATH)")
    a = ap.parse_args()
    sys.stdout.reconfigure(errors="backslashreplace")
    loadcap = shutil.which("loadcap")
    if not (a.claude and loadcap and shutil.which("npm")):
        sys.exit("claude, npm and loadcap must be in PATH")
    top = os.path.realpath(tempfile.mkdtemp(prefix="loadcap-claude-"))
    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    wrong = []
    try:
        project = os.path.join(top, "a project")
        programs = os.path.join(project, "node_modules", ".bin")
        os.makedirs(programs)
        for name, text in (("vite", "#!/bin/sh\necho %s\n"), ("vite.cmd", "@echo %s\r\n")):         # (the hook reads the script: it has to be a heavy one)
            with open(os.path.join(programs, name), "w", newline="") as f:
                f.write(text % SAYS)
            os.chmod(os.path.join(programs, name), 0o755)
        with open(os.path.join(project, "package.json"), "w") as f:
            json.dump({"name": "x", "version": "1.0.0", "scripts": {"build": "vite build"}}, f)
        with Instance() as inst:
            env = inst.env(HOME=os.path.join(top, "home"), USERPROFILE=os.path.join(top, "home"), CLAUDE_CONFIG_DIR=os.path.join(top, "home", ".claude"), ANTHROPIC_API_KEY="none", CLAUDE_CODE_USE_POWERSHELL_TOOL="1",
                           ANTHROPIC_BASE_URL="http://127.0.0.1:%d" % server.server_port, CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1")
            for n in list(env):         # (this may itself run in Claude Code, or in an app that hands it another address or key)
                if n == "CLAUDECODE" or n.startswith(("CLAUDE_CODE_", "ANTHROPIC_")) and n not in (
                        "CLAUDE_CODE_USE_POWERSHELL_TOOL", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "CLAUDE_CODE_GIT_BASH_PATH", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"):
                    del env[n]
            os.makedirs(env["CLAUDE_CONFIG_DIR"])
            subprocess.run([loadcap, "agents", "install", "--claude", "--hooks"], env=env, check=True, timeout=120, cwd=project)

            def session(tool, *options):
                """-> (what Claude Code got from the shell, the jobs that this made)"""
                Model.tool, Model.results, before = tool, [], {j["id"] for j in jobs(inst)}
                p = subprocess.run([a.claude, "-p", "Build it.", "--permission-mode", "bypassPermissions"] + list(options), env=env, cwd=project, timeout=240,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
                if not Model.results:
                    print(p.stdout.decode("utf-8", "replace")[-2000:])
                return "\n".join(Model.results), [j for j in jobs(inst) if j["id"] not in before]

            def check(ok, what, *seen):
                print("%s  %s%s" % ("ok   " if ok else "WRONG", what, "" if ok else ": %r" % (seen,)), flush=True)
                if not ok:
                    wrong.append(what)

            session(None)               # (only to see which shells there are)
            for tool in ("Bash", "PowerShell"):
                if tool not in Model.offered:
                    check(tool not in a.need, "%s: not offered by this Claude Code" % tool, sorted(Model.offered))
                    continue
                got, made = session(tool)
                if "is not available on this system" in got:            # (PowerShell on a Mac without it)
                    check(tool not in a.need, "%s: not on this computer" % tool, got)
                    continue
                check(SAYS in got and len(made) == 1, "%s: `%s` ran in the queue, and Claude Code got its output" % (tool, LINE), got, made)
                got, made = session(tool, "--disallowedTools", "%s(%s:*)" % (tool, LINE))
                check(got and SAYS not in got and not made, "%s: a rule in --disallowedTools still stops it" % tool, got, made)
    finally:
        server.shutdown()
        shutil.rmtree(top, ignore_errors=True)
    sys.exit(1 if wrong else 0)


if __name__ == "__main__":
    main()
