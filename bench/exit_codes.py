#!/usr/bin/env python3
"""What do test runners and build tools return when the tests didn't really run?

    python exit_codes.py FOLDER            # the projects are made in FOLDER; prints a table and writes FOLDER/exit_codes.json

For each tool that is on the PATH, a tiny project with one quick and one slow test:
  passes    all tests, as a check of the method: 0
  fails     one test fails on purpose, as a check of the method: not 0
  no such   the name of a test that doesn't exist
  no file   a test file (for Cargo a test target, for Go a folder) that doesn't exist
  killed    SIGKILL to the process that runs the slow test, as Linux does when the memory runs out
  stopped   SIGTERM to the whole process group while the slow test runs, as a stop button or a time limit does
Then the same failing script behind a pipe and in front of another command, in bash and zsh.
The runners for JavaScript are looked for in FOLDER/js/node_modules/.bin. Works on macOS and Linux.
"""
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import time

WAIT = 90
JS_SLOW = """
const wait = async () => {
  if (process.env.MARK) { require('fs').writeFileSync(process.env.MARK, String(process.pid)); await new Promise(r => setTimeout(r, 30000)); }
};
"""
FILES = {
    "rs/Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n',
    "rs/src/lib.rs": """#[cfg(test)]
mod tests {
    #[test]
    fn adds() { assert_eq!(1 + 1, if std::env::var("FAIL").is_ok() { 3 } else { 2 }); }
    #[test]
    fn slow() {
        if let Ok(mark) = std::env::var("MARK") {
            std::fs::write(mark, std::process::id().to_string()).unwrap();
            std::thread::sleep(std::time::Duration::from_secs(30));
        }
    }
}
""",
    "go/go.mod": "module demo\n\ngo 1.21\n",
    "go/demo_test.go": """package demo

import (
	"os"
	"strconv"
	"testing"
	"time"
)

func TestAdds(t *testing.T) {
	if os.Getenv("FAIL") != "" {
		t.Fatal("on purpose")
	}
}

func TestSlow(t *testing.T) {
	if mark := os.Getenv("MARK"); mark != "" {
		os.WriteFile(mark, []byte(strconv.Itoa(os.Getpid())), 0o600)
		time.Sleep(30 * time.Second)
	}
}
""",
    "py/test_demo.py": """import os
import time
import unittest


class Demo(unittest.TestCase):
    def test_adds(self):
        self.assertFalse(os.environ.get("FAIL"))

    def test_slow(self):
        if os.environ.get("MARK"):
            with open(os.environ["MARK"], "w") as f:
                f.write(str(os.getpid()))
            time.sleep(30)
""",
    "js/jest/demo.test.js": JS_SLOW + "test('adds', () => { expect(process.env.FAIL).toBeUndefined(); });\ntest('slow', wait, 60000);\n",
    "js/jest/other.test.js": "test('other', () => {});\n",
    "js/jest/package.json": '{"name": "demo-jest", "private": true}\n',
    "js/vitest/demo.test.mjs": "import { createRequire } from 'node:module';\nimport { test, expect } from 'vitest';\nconst require = createRequire(import.meta.url);\n"
                               + JS_SLOW + "test('adds', () => { expect(process.env.FAIL).toBeUndefined(); });\ntest('slow', wait, 60000);\n",
    "js/vitest/package.json": '{"name": "demo-vitest", "private": true}\n',
    "js/mocha/test.js": "const assert = require('assert');\n" + JS_SLOW
                        + "it('adds', () => { assert(!process.env.FAIL); });\nit('slow', async function () { this.timeout(60000); await wait(); });\n",
    "js/mocha/package.json": '{"name": "demo-mocha", "private": true}\n',
    "js/node/demo.test.js": "const { test } = require('node:test');\nconst assert = require('assert');\n" + JS_SLOW
                            + "test('adds', () => { assert(!process.env.FAIL); });\ntest('slow', wait);\n",
    "js/playwright/demo.spec.js": "const { test, expect } = require('@playwright/test');\n" + JS_SLOW
                                  + "test('adds', () => { expect(process.env.FAIL).toBeUndefined(); });\ntest('slow', async () => { test.setTimeout(60000); await wait(); });\n",
    "js/playwright/package.json": '{"name": "demo-playwright", "private": true}\n',
    "js/bun/demo.test.js": "import { test, expect } from 'bun:test';\n" + JS_SLOW
                           + "test('adds', () => { expect(process.env.FAIL).toBeUndefined(); });\ntest('slow', wait, 60000);\n",
    "js/build.js": JS_SLOW + "if (process.env.FAIL) process.exit(3);\nwait().then(() => console.log('built'));\n",
    "js/npm/package.json": '{"name": "demo-npm", "private": true, "scripts": {"build": "node ../build.js"}}\n',
    "js/turbo/package.json": '{"name": "mono", "private": true, "packageManager": "npm@11.0.0", "workspaces": ["packages/*"]}\n',
    "js/turbo/package-lock.json": '{"name": "mono", "lockfileVersion": 3, "requires": true, "packages": {"": {"name": "mono", "workspaces": ["packages/*"]}, '
                                  '"node_modules/a": {"resolved": "packages/a", "link": true}, "packages/a": {"name": "a", "version": "1.0.0"}}}\n',
    "js/turbo/turbo.json": '{"tasks": {"build": {"cache": false, "passThroughEnv": ["MARK", "FAIL"]}}}\n',
    "js/turbo/packages/a/package.json": '{"name": "a", "version": "1.0.0", "scripts": {"build": "node ../../../build.js"}}\n',
    "js/pnpm/package.json": '{"name": "mono", "private": true}\n',
    "js/pnpm/pnpm-workspace.yaml": "packages: ['packages/*']\n",
    "js/pnpm/packages/a/package.json": '{"name": "a", "version": "1.0.0", "scripts": {"build": "node ../../../build.js"}}\n',
    "swift/Package.swift": '// swift-tools-version:5.9\nimport PackageDescription\nlet package = Package(name: "Demo", targets: [.target(name: "Demo"), '
                           '.testTarget(name: "DemoTests", dependencies: ["Demo"])])\n',
    "swift/Sources/Demo/Demo.swift": "public let two = 2\n",
    "swift/Tests/DemoTests/DemoTests.swift": """import Foundation
import Testing
import XCTest

final class DemoTests: XCTestCase {
    func testAdds() { XCTAssertNil(ProcessInfo.processInfo.environment["FAIL"]) }
    func testSlow() {
        guard let mark = ProcessInfo.processInfo.environment["MARK"] else { return }
        try! String(getpid()).write(toFile: mark, atomically: true, encoding: .utf8)
        sleep(30)
    }
}

@Test func newStyle() { #expect(1 + 1 == 2) }
""",
    "sh/tests.sh": "echo '2 tests failed'\nexit 1\n",
    "make/Makefile": "all: ; node ../js/build.js\n",
}
PYTEST = "python -m pytest -q -p no:cacheprovider"
SWIFT = "swift test --disable-sandbox"        # so that it can run inside another sandbox
# name: (folder, all tests, with the name of a test that doesn't exist, with a file that doesn't exist, how it tells its version)
TOOLS = {
    "cargo test": ("rs", "cargo test", "cargo test nosuchtest", "cargo test --test nosuchfile", "cargo --version"),
    "go test": ("go", "go test ./...", "go test -run NoSuchTest ./...", "go test ./nosuchfolder", "go version"),
    "swift test": ("swift", SWIFT, SWIFT + " --filter nosuchtest", None, "swift --version 2>/dev/null"),
    "pytest": ("py", PYTEST, PYTEST + " -k nosuchtest", PYTEST + " nosuchfile.py", "python -m pytest --version"),
    "pytest -n 2": ("py", PYTEST + " -n 2", PYTEST + " -n 2 -k nosuchtest", PYTEST + " -n 2 nosuchfile.py",
                    "python -c 'import xdist; print(\"xdist\", xdist.__version__)'"),
    "unittest": ("py", "python -m unittest", "python -m unittest -k nosuchtest", "python -m unittest nosuchfile", "python --version"),
    "jest": ("js/jest", "jest", "jest -t nosuchtest", "jest nosuchfile", "jest --version"),
    "vitest run": ("js/vitest", "vitest run", "vitest run -t nosuchtest", "vitest run nosuchfile", "vitest --version"),
    "mocha": ("js/mocha", "mocha test.js", "mocha test.js -g nosuchtest", "mocha nosuchfile.js", "mocha --version"),
    "mocha --fail-zero": ("js/mocha", "mocha --fail-zero test.js", "mocha --fail-zero test.js -g nosuchtest", "mocha --fail-zero nosuchfile.js",
                          "mocha --version"),
    "node --test": ("js/node", "node --test", "node --test --test-name-pattern nosuchtest", "node --test nosuchfile.js", "node --version"),
    "bun test": ("js/bun", "bun test", "bun test -t nosuchtest", "bun test nosuchfile", "bun --version"),
    "playwright test": ("js/playwright", "playwright test", "playwright test -g nosuchtest", "playwright test nosuchfile", "playwright --version"),
    "npm run": ("js/npm", "npm run build", None, None, "npm --version"),
    "turbo run": ("js/turbo", "turbo run build", None, None, "turbo --version"),
    "pnpm -r run": ("js/pnpm", "pnpm -r run build", None, None, "pnpm --version"),
    "make": ("make", "make", None, None, "make --version"),
}
SHELL = ["sh tests.sh", "sh tests.sh | tail -5", "set -o pipefail; sh tests.sh | tail -5", "sh tests.sh | tee log", "sh tests.sh > log; tail -5 log",
         "sh tests.sh; echo finished", "sh tests.sh | tail -5; echo \"code ${PIPESTATUS[0]}\"", "set -o pipefail; yes | head -1"]


def run(cmd, cwd, env, mark=None, how=None):
    """Exit code (negative: ended by that signal) and output. With how, the slow test is waited for and then ended."""
    env = dict(env)
    if mark:
        env["MARK"] = mark
    p = subprocess.Popen(["/bin/sh", "-c", "exec " + cmd], cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, start_new_session=True)
    os.set_blocking(p.stdout.fileno(), False)
    out, end, done = b"", time.time() + WAIT, None
    while time.time() < end and p.poll() is None:
        out += p.stdout.read() or b""
        if mark and not done and os.path.exists(mark) and os.path.getsize(mark):
            time.sleep(1)
            with open(mark) as f:
                worker = int(f.read())
            if how == "killed":
                os.kill(worker, signal.SIGKILL)
            else:
                os.killpg(p.pid, signal.SIGTERM)
            done = time.time()
        time.sleep(0.05)
    timed_out = p.poll() is None
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except OSError:
        pass
    p.wait()
    time.sleep(0.1)
    out += p.stdout.read() or b""
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", out.decode("utf-8", "replace"))
    r = {"command": cmd, "exit": "still running after %d s" % WAIT if timed_out else p.returncode, "output": text[-1500:]}
    if mark:
        r["reached the slow test"] = bool(done)
        if done and not timed_out:
            r["seconds until it ended"] = round(time.time() - done, 1)
        if done and how == "killed" and worker == p.pid:
            r["was the tool itself"] = True
    return r


def main():
    top = os.path.realpath(sys.argv[1])
    only = sys.argv[2:]
    for name, text in FILES.items():
        path = os.path.join(top, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)
    path = os.path.join(top, "js", "node_modules", ".bin") + os.pathsep + os.environ["PATH"]
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "AI_AGENT", "npm_"))}
    env.update(PATH=path, CI="1", NO_COLOR="1", TURBO_TELEMETRY_DISABLED="1", DO_NOT_TRACK="1", CARGO_TERM_COLOR="never",
               CARGO_NET_OFFLINE="true", GOFLAGS="-count=1", PYTHONDONTWRITEBYTECODE="1")
    results = {"system": platform.platform(), "date": time.strftime("%Y-%m-%d", time.gmtime()), "tools": {}}
    for tool, (folder, everything, wrong, nofile, version) in TOOLS.items():
        cwd = os.path.join(top, folder)
        if only and tool not in only or not shutil.which(everything.split()[0], path=path):
            continue
        v = subprocess.run(["/bin/sh", "-c", version], cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        if v.returncode:
            continue
        row = {"version": v.stdout.decode().strip().splitlines()[0]}
        row["passes"] = run(everything, cwd, env)
        row["fails"] = run(everything, cwd, dict(env, FAIL="1"))
        if wrong:
            row["no such"] = run(wrong, cwd, env)
        if nofile:
            row["no file"] = run(nofile, cwd, env)
        for how in ("killed", "stopped"):
            mark = os.path.join(top, "mark")
            if os.path.exists(mark):
                os.unlink(mark)
            row[how] = run(everything, cwd, env, mark, how)
        results["tools"][tool] = row
        print("%-16s %s  (%s)" % (tool, "  ".join("%s: %s" % (k, row[k]["exit"]) for k in ("passes", "fails", "no such", "no file", "killed", "stopped") if k in row),
                                  row["version"]), flush=True)
    results["shell"] = {}
    for shell in ("bash", "zsh"):
        if not shutil.which(shell) or only:
            continue
        results["shell"][shell] = rows = []
        for cmd in SHELL:
            p = subprocess.run([shell, "-c", cmd], cwd=os.path.join(top, "sh"), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            rows.append({"command": cmd, "exit": p.returncode, "output": p.stdout.decode()})
            print("%-5s %-55s %s  %r" % (shell, cmd, p.returncode, p.stdout.decode()))
    with open(os.path.join(top, "exit_codes.json"), "w") as f:
        f.write(json.dumps(results, indent=1).replace(top, "FOLDER").replace(os.path.expanduser("~"), "HOME") + "\n")


if __name__ == "__main__":
    main()
