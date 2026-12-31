"""scripts/together.py: the pages in site/run-two-at-once/ say what bench/together/ says, and a wrong entry is named."""
import copy
import importlib.util
import re
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("together", Path(__file__).resolve().parents[2] / "scripts" / "together.py")
together = importlib.util.module_from_spec(spec)
spec.loader.exec_module(together)


@pytest.fixture
def families():
    return copy.deepcopy(together.load())


def test_pages_are_up_to_date():
    assert together.stale() == [], "run python scripts/together.py"


def test_data_has_no_faults(families):
    assert together.problems(families) == []


@pytest.mark.parametrize("change, said", [
    (lambda t: t.pop("do"), "has no do"),
    (lambda t: t["two_folders"].update(verdict="fine"), "verdict 'fine' is none of"),
    (lambda t: t["two_folders"].update(verdict="safe", rounds=10, bad=2), "verdict safe, but 2 of 10 rounds were bad"),
    (lambda t: t["same_folder"].update(verdict="breaks", rounds=10, bad=0), "verdict breaks, but 0 of 10 rounds were bad"),
    (lambda t: t["same_folder"].update(rounds=10, bad=11), "11 bad of 10 rounds"),
    (lambda t: t["same_folder"].update(says="It works"), "must be a whole sentence"),
    (lambda t: t.update(scripts=["scripts/none.py"]), "there is no scripts/none.py"),
    (lambda t: t.update(notes=["in /Users/somebody/x"]), "somebody's own computer"),
])
def test_a_wrong_entry_is_named(families, change, said):
    change(families[0]["tools"][0])
    found = together.problems(families)
    assert len(found) == 1 and said in found[0] and found[0].startswith("npm-pnpm-yarn-bun.json")


def test_text_is_escaped_and_marked():
    assert together.text("run `a <b>` & see owner/project#12, https://example.org/x.") == (
        'run <code>a &lt;b&gt;</code> &amp; see <a href="https://github.com/owner/project/issues/12">owner/project#12</a>, '
        '<a href="https://example.org/x">example.org/x</a>.')
    assert together.text("it doesn't") == "it doesn’t"


def test_every_entry_is_in_the_table_with_its_messages(families):
    page = (together.SITE / "run-two-at-once" / "index.html").read_text(encoding="utf-8")
    rows = re.findall(r'<tr data-two="(.*?)" data-same="(.*?)" data-q="(.*?)"><th scope="row"><a href="(.*?)">(.*?)</a>', page)
    tools = [t for f in families for t in f["tools"]]
    assert [(two, same) for two, same, *_ in rows] == [(t["two_folders"]["verdict"], t["same_folder"]["verdict"]) for t in tools]
    assert "enotempty" in rows[0][2] and rows[0][4] == "npm"
    for _, _, _, url, name in rows:
        path, anchor = url.split("#")
        assert 'id="%s"' % anchor in (together.SITE / path[len("/loadcap/"):] / "index.html").read_text(encoding="utf-8"), name
    assert '<form id="find" role="search" hidden>' in page      # without JavaScript there is only the table


def test_the_sitemap_keeps_the_other_pages(families):
    pages = {together.PATH: '"dateModified": "2027-01-01"'}
    old = (together.SITE / "sitemap.xml").read_text(encoding="utf-8")
    new = together.sitemap(families, pages)
    others = [line for line in old.split("\n") if together.PATH not in line]
    assert [line for line in new.split("\n") if together.PATH not in line] == others
    assert new.count(together.PATH) == 1 and "<lastmod>2027-01-01</lastmod>" in new
