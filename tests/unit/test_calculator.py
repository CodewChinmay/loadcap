"""site/how-many-coding-agents-at-once/: its numbers are the measured ones, and its table says what its own script computes."""
import json
import re
import shutil
import statistics
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PAGE = (REPO / "site/how-many-coding-agents-at-once/index.html").read_text(encoding="utf-8")
SUM = PAGE[PAGE.rindex("<script>") + len("<script>"):PAGE.index("const $ =")]      # the part without the page
JOBS = {name: (float(gb), float(busy)) for name, gb, busy in re.findall(r"(\w+): \{ gb: ([\d.]+), busy: ([\d.]+)", SUM)}
RESULTS = REPO / "bench" / "results"


def alone(pattern):
    """The runs of one job alone: its busy cores, and its peak memory (macOS) or how much more memory was in use (Linux)."""
    cores, gb = [], []
    for f in sorted(RESULTS.glob(pattern)):
        run = next(r for r in json.loads(f.read_text(encoding="utf-8"))["results"] if r["mode"] == "solo")
        cores.append(run["cpu_busy_core_s"] / run["wall_s"])
        gb.append(run["job_records"][0].get("peak_footprint_gb") or run["peak_ram_in_use_gb"] - run["ram_in_use_before_gb"])
    return statistics.mean(gb), statistics.mean(cores)


@pytest.mark.parametrize("job, pattern", [
    ("vite", "oversubscribed-macos-20261226/oversubscribed-macos-excalidraw-*.json"),
    ("large", "oversubscribed-20261226/oversubscribed-grafana-*.json"),
    ("types", "oversubscribed-20261226/oversubscribed-vscode-*.json"),
    ("swift", "oversubscribed-macos-20261226/trial/trial-swift-format.json"),
])
def test_sizes_are_the_measured_ones(job, pattern):
    gb, cores = alone(pattern)
    assert JOBS[job] == (pytest.approx(gb, abs=0.1), pytest.approx(cores, abs=0.06))


@pytest.mark.skipif(not shutil.which("node"), reason="needs Node")
def test_table_and_example_say_what_the_script_computes():
    rows = re.findall(r'<tr><th scope="row">(\d+) GB, (\d+) cores</th>(.*?)</tr>', PAGE)
    assert len(rows) == 7
    ask = [[int(ram), int(cores)] for ram, cores, _ in rows] + [[16, 8]]
    script = SUM + "console.log(JSON.stringify(%s.map(([m, c]) => ['vite', 'large', 'types'].map((j) => fit(m, c, guess(m), JOBS[j].gb, JOBS[j].busy)))))" % json.dumps(ask)
    out = json.loads(subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, timeout=60).stdout)
    for (_, _, cells), fits in zip(rows, out):
        assert re.findall(r"<td[^>]*>(.*?)</td>", cells) == ["1, just" if f["just"] else str(f["n"] or "none") for f in fits]
    assert '<p class="big" id="big">%d builds at once</p>' % out[-1][0]["n"] in PAGE


TRANSLATIONS = sorted(REPO.glob("site/*/how-many-coding-agents-at-once/index.html"))


def without_words(page):
    """The part without the page, its sentences emptied."""
    return re.sub(r"'[^'\n]{25,}'", "''", page[page.rindex("<script>") + len("<script>"):page.index("const $ =")])


@pytest.mark.parametrize("path", TRANSLATIONS, ids=lambda p: p.parts[-3])
def test_translation_computes_and_shows_the_same(path):
    page = path.read_text(encoding="utf-8")
    assert without_words(page) == without_words(PAGE)
    tables = [re.findall(r'<tr><th scope="row">(\d+) GB.*?</tr>|<td data-l="[^"]*">(\d+)', p[p.index('id="sizes"'):p.index('id="sources"')]) for p in (page, PAGE)]
    assert tables[0] == tables[1]
