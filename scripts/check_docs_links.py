#!/usr/bin/env python3
"""Checks that the links to the files of this repository lead somewhere (standard library only, needs git).

    python scripts/check_docs_links.py

- Every relative link in a *.md file leads to a file or folder of the repository, and its #anchor to a heading there
  or to an <a id="...">.
- The same for every link to a file on GitHub's main, wherever it is: in the website, the program's messages, the packages.

A file counts under its exact name: GitHub tells README.md from readme.md, macOS and Windows don't.
scripts/check_site.py checks the rest of the website.
"""
import html
import posixpath
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
ON_MAIN = re.compile(r"https://(?:github\.com/Ibrahem-al/loadcap/(?:blob|tree|raw)|raw\.githubusercontent\.com/Ibrahem-al/loadcap)"
                     r"/main/([^\s\"'`<>()\\]+)")
MD_LINK = re.compile(r"\]\(\s*<?([^\s()<>]+)|^ {0,3}\[[^\]\n]+\]:\s*<?([^\s<>]+)|\b(?:href|src|srcset)=\"([^\"\s]+)", re.M)
FENCE = re.compile(r"^([ >]*)(`{3,}|~{3,}).*?(?:^[ >]*\2[`~]*[ \t]*$|\Z)", re.M | re.S)
TEXT = {".md", ".py", ".html", ".json", ".js", ".mjs", ".ts", ".tsx", ".sh", ".toml", ".yml", ".yaml", ".txt", ".xml", ".rb", ".swift"}


def without_code(text):
    """Markdown with its code blocks emptied; the lines keep their numbers."""
    return FENCE.sub(lambda m: "\n" * m.group().count("\n"), text)


def slug(heading):
    """The anchor GitHub makes of a heading: small letters, no punctuation, a hyphen for each space."""
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)               # of a link only its text
    text = "".join(part if i % 2 else html.unescape(re.sub(r"<[^>]+>", "", part))      # no tags, but `<id>` in code stays
                   for i, part in enumerate(re.split(r"`+", text)))
    return re.sub(r"[^\w\- ]", "", text.strip().lower()).replace(" ", "-")


def anchors(text):
    """All that a #... can name in this Markdown text."""
    text, found, seen = without_code(text), set(), {}
    for heading in re.findall(r"^ {0,3}#{1,6}[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$", text, re.M):
        name = slug(heading)
        seen[name] = seen.get(name, -1) + 1
        found.add("%s-%d" % (name, seen[name]) if seen[name] else name)      # the second one of the same words gets -1
    return found | set(re.findall(r"<[a-z][^>]*\b(?:id|name)=\"([^\"]+)\"", text))


def links(name, text):
    """(line, path in the repository, anchor) of every link in this file that leads into the repository."""
    if name.endswith(".md"):
        text = without_code(text)
        for m in MD_LINK.finditer(text):
            to = next(g for g in m.groups() if g)
            if not re.match(r"[a-z][a-z0-9+.-]*:|//", to, re.I):
                path, _, anchor = to.partition("#")
                path = posixpath.normpath(posixpath.join(posixpath.dirname(name), urllib.parse.unquote(path))) if path else name
                yield text.count("\n", 0, m.start()) + 1, path, anchor
    for m in ON_MAIN.finditer(text):
        path, _, anchor = m.group(1).rstrip(".,;:").partition("#")
        yield text.count("\n", 0, m.start()) + 1, posixpath.normpath(urllib.parse.unquote(path)), anchor


def check(files):
    """The problems in {path: text}, as lines to print. A file whose content doesn't matter here has the text None."""
    folders = {"."} | {"/".join(f.split("/")[:n]) for f in files for n in range(1, f.count("/") + 1)}
    known, problems = {}, []
    for name in sorted(files):
        for line, path, anchor in links(name, files[name] or ""):
            if path not in files and path not in folders:
                problems.append("%s:%d: no such file: %s" % (name, line, path))
            elif anchor and path.endswith(".md"):
                if path not in known:
                    known[path] = anchors(files[path])
                if urllib.parse.unquote(anchor) not in known[path]:
                    problems.append("%s:%d: no such anchor: %s#%s" % (name, line, path, anchor))
    return problems


def repository():
    """{path: text} of what git has or would add here, so no node_modules and no .venv."""
    listed = subprocess.run(["git", "-C", str(REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                            check=True, stdout=subprocess.PIPE).stdout.decode("utf-8").split("\0")
    return {f: (REPO / f).read_text(encoding="utf-8") if Path(f).suffix in TEXT else None
            for f in listed if f and (REPO / f).is_file()}


def main():
    files = repository()
    problems = check(files)
    for p in problems:
        print("ERROR " + p)
    print("%d problems" % len(problems) if problems else
          "ok: %d links in %d files" % (sum(1 for f in files for _ in links(f, files[f] or "")), len(files)))
    sys.exit(bool(problems))


if __name__ == "__main__":
    main()
