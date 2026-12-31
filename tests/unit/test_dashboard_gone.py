"""`brew upgrade` deletes the old version's folder, with the dashboard in it, while its coordinator still runs."""
import shutil
import urllib.error
import urllib.request

import pytest

from instance import Instance
from real_runs import until


def _get(url):
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


@pytest.mark.parametrize("opened_before", [False, True])
def test_the_page_says_what_to_do_after_an_upgrade(tmp_path, monkeypatch, opened_before):
    dist = tmp_path / "dashboard"
    dist.mkdir()
    (dist / "index.html").write_text("the dashboard")
    monkeypatch.setenv("LOADCAP_DASHBOARD_DIR", str(dist))
    with Instance() as inst:
        if opened_before:
            assert _get(inst.url + "/") == (200, "the dashboard")
        until(lambda: shutil.rmtree(str(dist), ignore_errors=True) or not dist.exists())     # (Windows: not while the answer above is being closed)
        status, page = _get(inst.url + "/")
        assert status == 404 and "loadcap was upgraded" in page and "<code>loadcap doctor</code>" in page
        assert _get(inst.url + "/health") == (200, "ok")


def test_the_browser_asks_for_the_page_again_after_an_upgrade(tmp_path, monkeypatch):
    (tmp_path / "index.html").write_text("the dashboard")
    monkeypatch.setenv("LOADCAP_DASHBOARD_DIR", str(tmp_path))
    with Instance() as inst:
        with urllib.request.urlopen(inst.url + "/", timeout=10) as r:
            assert r.headers["Cache-Control"] == "no-cache" and r.headers["X-Frame-Options"] == "DENY"
            etag = r.headers["ETag"]
        with pytest.raises(urllib.error.HTTPError) as same:       # ...and that costs an answer without the page
            urllib.request.urlopen(urllib.request.Request(inst.url + "/", headers={"If-None-Match": etag}), timeout=10)
        assert same.value.code == 304 and same.value.headers["Cache-Control"] == "no-cache"
