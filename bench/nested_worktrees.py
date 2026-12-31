#!/usr/bin/env python3
"""Which JavaScript tools also check the git worktrees that lie inside the repository, as .claude/worktrees/ does?

    python bench/nested_worktrees.py [--eslint 9] > result.txt      # needs git, Node 22 or later and the network (npm, about 250 MB)

It makes a small TypeScript repository with 10 test files in a new temporary folder, adds three worktrees and counts the files each tool looks
at, in the main checkout and in a worktree. The folder is deleted at the end. Not measured: speed or memory.
"""
import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

TOOLS = ["typescript-eslint", "typescript@6", "prettier", "jest", "@types/jest", "@swc/jest", "@swc/core", "vitest", "vite", "@biomejs/biome",
         "oxlint", "stylelint", "stylelint-config-standard", "knip"]
FILES = {
    "package.json": '{ "name": "nested", "private": true, "version": "1.0.0" }\n',
    "tsconfig.json": '{ "compilerOptions": { "strict": true, "noEmit": true, "module": "esnext", "moduleResolution": "bundler",'
                     ' "target": "es2022", "skipLibCheck": true, "types": ["jest"] } }\n',
    "eslint.config.mjs": 'import tseslint from "typescript-eslint"\nexport default tseslint.config(tseslint.configs.recommended)\n',
    "jest.config.cjs": 'module.exports = { transform: { "\\\\.ts$": ["@swc/jest", {}] } }\n',
    "vitest.config.mjs": "export default { test: { globals: true } }\n",
    "biome.json": "{}\n",
    ".stylelintrc.json": '{ "extends": "stylelint-config-standard" }\n',
    "styles/a.css": ".a { color: red; }\n",
    ".gitignore": "node_modules/\n.claude/worktrees/\nworktrees/\n",
}
for n in range(1, 11):
    FILES["src/m%d.ts" % n] = "export function add%d(a: number, b: number): number { return a + b + %d }\n" % (n, n)
    FILES["test/m%d.test.ts" % n] = ('import { add%d } from "../src/m%d"\n\ntest("add%d", () => { expect(add%d(1, 1)).toBe(2 + %d) })\n' % ((n,) * 5))


def sh(cmd, cwd):
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=dict(os.environ, NO_COLOR="1", CI="1"))
    return p.returncode, p.stdout, p.stderr


def look(root, cwd, title):
    """One line for each tool: how many files, and how many of them in another worktree."""
    print("\n" + title)
    tool = lambda name, *args: sh([str(root / "node_modules/.bin" / name)] + list(args), cwd)  # noqa: E731

    def line(name, files, note=""):
        files = [os.path.relpath(os.path.join(str(cwd), f), str(cwd)) for f in files]
        other = sum("worktrees/" in f for f in files)
        print("  %-10s %4d files, %3d of them in worktrees  %s" % (name, len(files), other, note))

    out = json.loads(tool("eslint", ".", "-f", "json")[1])
    wrong = [m["message"].split("\n")[0] for f in out for m in f["messages"]]
    line("eslint", [f["filePath"] for f in out], "%d errors %s" % (len(wrong), wrong[0][:110] if wrong else ""))
    line("prettier", tool("prettier", ".", "-l")[1].split("\n")[:-1], "(lists only files it would change)")
    line("tsc", [f for f in tool("tsc", "--listFilesOnly")[1].split() if "/node_modules/" not in f])
    line("jest", [f for f in tool("jest", "--listTests")[1].split("\n") if f.endswith(".test.ts")])
    line("vitest", [f for f in tool("vitest", "list", "--filesOnly")[1].split("\n") if f.endswith(".test.ts")])
    line("stylelint", [f["source"] for f in json.loads("[" + "".join(tool("stylelint", "**/*.css", "-f", "json")[1:]).partition("[")[2])])
    line("knip", re.findall(r"^\S+\.(?:ts|mjs|cjs|css)\b", tool("knip", "--include", "files", "--no-exit-code")[1], re.M), "(lists only files it calls unused)")
    print("  %-10s %4d files" % ("oxlint", json.loads(tool("oxlint", ".", "-f", "json")[1])["number_of_files"]))
    code, out, err = tool("biome", "lint", ".")
    print("  %-10s exit code %d: %s" % ("biome", code, " ".join((re.findall(r"Checked \d+ files|Found a nested root.*", out + err) or ["?"])[:1])))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--eslint", default="10")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory(prefix="nested-worktrees-") as tmp:
        root = Path(tmp).resolve() / "repo"
        for name, text in FILES.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")

        def git(*a):
            subprocess.run(["git", "-c", "user.name=bench", "-c", "user.email=bench@example.invalid", "-c", "commit.gpgsign=false"] + list(a),
                           cwd=root, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        subprocess.run(["npm", "i", "-D", "--no-audit", "--no-fund", "--silent", "eslint@" + args.eslint] + TOOLS, cwd=root, check=True)
        git("init", "-q")
        git("add", "-A")
        git("commit", "-qm", "one")
        print(sh(["npm", "ls", "--depth", "0"], root)[1].replace(str(root), "").strip())
        look(root, root, "Main checkout, no worktrees")
        for name in "abc":
            git("worktree", "add", "-q", ".claude/worktrees/" + name, "-b", name)
        look(root, root, "Main checkout, three worktrees in .claude/worktrees/, which .gitignore names")
        look(root, root / ".claude/worktrees/a", "Inside .claude/worktrees/a")
        ignored = (root / ".gitignore").read_text()
        (root / ".gitignore").write_text("node_modules/\n")
        look(root, root, "Main checkout, three worktrees in .claude/worktrees/, .gitignore does not name them")
        (root / ".gitignore").write_text(ignored)
        (root / "worktrees").mkdir()
        for name in "abc":
            git("worktree", "move", ".claude/worktrees/" + name, "worktrees/" + name)
        look(root, root, "Main checkout, three worktrees in worktrees/ (no dot), which .gitignore names")


if __name__ == "__main__":
    main()
