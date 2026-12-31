"""scripts/check_docs_links.py: no link to a file of this repository leads nowhere. And the commands in the docs have the options written there. No network."""
import importlib.util
import re
from pathlib import Path

import pytest

from loadcap import cli

spec = importlib.util.spec_from_file_location("check_docs_links", Path(__file__).resolve().parents[2] / "scripts" / "check_docs_links.py")
links = importlib.util.module_from_spec(spec)
spec.loader.exec_module(links)


@pytest.mark.skipif(not (links.REPO / ".git").exists(), reason="git says which files are the repository's, and this copy has no .git")
def test_the_links_of_this_repository():
    assert links.check(links.repository()) == []


def test_anchors_are_those_of_github():
    text = ("# Free disk space\n## Giving up after a while: `--max-wait`\n### The project file: `.loadcap.json`\n## A [link](x.md) & `<b>`\n"
            "## Free disk space\n```sh\n# a comment\n```\n<a id=\"old-name\"></a>\n")
    assert links.anchors(text) == {"free-disk-space", "giving-up-after-a-while---max-wait", "the-project-file-loadcapjson",
                                   "a-link--b", "free-disk-space-1", "old-name"}


def test_what_leads_nowhere_is_named_with_its_line():
    main = "https://github.com/Ibrahem-al/loadcap/blob/main/docs/"
    files = {
        "docs/run.md": "# Run\n[here](#run) [there](look.md#top) [the folder](../docs) [other](https://example.org/no.md#x)\n"
                       "```\n[in code](no.md)\n```\n[two\nlines](Look.md)\n",
        "docs/look.md": "## Top\n[gone](run.md#stop)\n\n[ref]: no.md\n<img src=\"no.png\">\n",
        "loadcap/a.py": "A = '%srun.md#run'\nB = '%srun.md#stop'\n" % (main, main),
        "site/index.html": "<a href=\"%sno.md\">" % main,
    }
    assert links.check(files) == [
        "docs/look.md:2: no such anchor: docs/run.md#stop",
        "docs/look.md:4: no such file: docs/no.md",
        "docs/look.md:5: no such file: docs/no.png",
        "docs/run.md:7: no such file: docs/Look.md",
        "loadcap/a.py:2: no such anchor: docs/run.md#stop",
        "site/index.html:1: no such file: docs/no.md",
    ]


def test_the_commands_in_the_docs_have_the_options_that_are_written_there():
    commands, seen, wrong = cli.build_parser().commands, set(), []
    known = {name: set(re.findall(r"(?<![\w-])--?[a-z][\w-]*", p.format_help())) for name, p in commands.items()}
    for path in [links.REPO / "README.md"] + sorted((links.REPO / "docs").glob("*.md")):
        text = path.read_text(encoding="utf-8").replace("\\\n", " ")
        for name, rest in re.findall(r"(?:^|[`$'(] ?|&& |Undo: )loadcap ([a-z][\w-]*)((?: [^\n`|;&#]*)?)", text, re.M):
            options = re.findall(r"(?<![\w-])--?[a-z][\w-]*", rest.split(" -- ")[0])
            seen.add(name)
            wrong += ["%s: loadcap %s%s" % (path.name, name, rest)] * (not set(options) <= known.get(name, set()))
    assert not wrong and {"run", "limits", "slots", "agents", "hook"} <= seen
