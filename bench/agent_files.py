#!/usr/bin/env python3
"""What do the AGENTS.md and CLAUDE.md files of 150 projects say about tests and builds?

    python agent_files.py              # the counts, from results/agent-files-20261230.json; no network
    python agent_files.py --check      # reads each quoted file again, at its commit, and looks for each quote
    python agent_files.py --who taking_turns    # the projects behind one count, with link and quote

--check fetches 121 files from raw.githubusercontent.com. It finds a wrong quote, line or link; whether
a quote belongs in its category is a matter of judgment, so please look at --who and object.
"""
import argparse
import concurrent.futures
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path

DATA = Path(__file__).resolve().parent / "results" / "agent-files-20261230.json"


def quotes(data):
    """(repository, commit, file, line, quote) for every code and every sentence."""
    commit = {p["repo"]: p["commit"] for p in data["projects"]}
    for p in data["projects"]:
        for said in p["says"].values():
            yield p["repo"], p["commit"], said["file"], said["line"], said["quote"]
    for s in data["sentences"]:
        yield s["repo"], commit[s["repo"]], s["file"], s["line"], s["quote"]


def link(repo, commit, file, line):
    return "https://github.com/%s/blob/%s/%s?plain=1#L%d" % (repo, commit, urllib.parse.quote(file), line)


def fetch(key):
    url = "https://raw.githubusercontent.com/%s/%s/%s" % (key[0], key[1], urllib.parse.quote(key[2]))
    try:
        with urllib.request.urlopen(url, timeout=30) as answer:
            return key, answer.read().decode("utf-8", "replace"), ""
    except OSError as e:
        return key, None, str(e)


def line_of(quote, text):
    """The line where the quote starts, or None. Line breaks and the marks at the start of a line don't count."""
    words = [re.escape(w) for w in quote.split() if w != "*"]
    found = re.search(r"[\s>#|*]+".join(words), text)
    return text.count("\n", 0, found.start()) + 1 if found else None


def check(data):
    every = list(quotes(data))
    texts, bad = {}, 0
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        for key, text, error in pool.map(fetch, sorted({q[:3] for q in every})):
            texts[key] = text
            if text is None:
                print("not read: %s %s: %s" % (key[0], key[2], error))
    for repo, commit, file, line, quote in every:
        text = texts[repo, commit, file]
        if text is None or line_of(quote, text) != line:
            bad += 1
            print("not found at that line: %s  %s" % (link(repo, commit, file, line), quote))
    print("%d quotes from %d files, %d not found" % (len(every), len(texts), bad))
    return 1 if bad else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="fetch the files and look for every quote")
    parser.add_argument("--who", metavar="CATEGORY", help="list the projects of one category")
    args = parser.parse_args()
    data = json.loads(DATA.read_text(encoding="utf-8"))
    if args.who:
        if args.who not in data["categories"]:
            parser.error("one of: " + ", ".join(data["categories"]))
        for p in data["projects"]:
            said = p["says"].get(args.who)
            if said:
                print("%s\n  %s\n  %s" % (p["repo"], said["quote"], link(p["repo"], p["commit"], said["file"], said["line"])))
        return 0
    if args.check:
        return check(data)
    projects = data["projects"]
    count = {c: sum(c in p["says"] for p in projects) for c in data["categories"]}
    for category in sorted(count, key=lambda c: -count[c]):
        print("%4d  %-26s %s" % (count[category], category, data["categories"][category]))
    print("%4d  %-26s %s" % (sum(not p["says"] for p in projects), "(none)", "nothing of this in the files at the root"))
    print("%4d  projects" % len(projects))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
