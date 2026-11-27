"""WO71 — recording a page of a live site, READ ONLY (`thrift relist-cycle --record <site> --url …`,
relistcycle.serve_record on the orders' probe of WO38): how a reader the cycle's gate needs — Poshmark's "in a buyer's
bundle", Depop's offers and messages — is found before it is written. Nothing is clicked; what is kept is shapes,
flags and counts — never a name, a title or a person's words; only the site's own host is opened, never a page that
marks her notifications seen."""
import asyncio
import json
from urllib.parse import urlparse

import pytest
from test_crosslist_flow import _settings
from test_poshmark_form import BASE, chrome, run  # noqa: F401 — the headless Chrome fixture

from thrift_agent import orders
from thrift_agent import relistcycle as rc
from thrift_agent.db import DB


@pytest.fixture
def s(tmp_path):
    return _settings(tmp_path)


@pytest.fixture
def db(s):
    return DB(s.path("db"))


def test_only_the_sites_own_pages_and_never_one_that_marks_things_seen():
    assert rc.record_url("poshmark", "/bundles/sell") == "https://poshmark.com/bundles/sell"
    assert rc.record_url("depop", "sellinghub/") == "https://www.depop.com/sellinghub/"
    assert rc.record_url("depop", "https://webapi.depop.com/api/v1/offers/?limit=5") == \
        "https://webapi.depop.com/api/v1/offers/?limit=5"
    for site, url in (("poshmark", "https://example.com/bundles"), ("depop", "http://www.depop.com/messages/"),
                      ("poshmark", "/news/order"), ("poshmark", "https://poshmark.com.evil.io/x"), ("ebay", "/sh/ovw")):
        with pytest.raises(ValueError):
            rc.record_url(site, url)


class Extension:
    """The extension's read-only "orders" probe job, as the driver hands it over."""
    name = "depop"

    def __init__(self):
        self.jobs = []

    async def _job(self, mode, job, timeout):
        self.jobs.append((mode, dict(job)))
        return {"event": "result", "url": "www.depop.com/sellinghub/offers/", "title": "Offers from a buyer's name",
                "resources": [{"url": "webapi.depop.com/api/v1/offers/", "http": 200,
                               "json": {"offers": [{"id": 1, "status": "<str>", "is_active": True}]}}],
                "documents": [], "testids": ["offers__row"], "status_texts": ["Shipped"],
                "links": {"/sellinghub/offers/": 3, "/somebuyer/": 2, "/messages/": 1},
                "rows": [{"title": "a buyer wrote this"}], "candidates": []}


def test_a_recording_is_asked_for_read_once_and_kept_without_a_name(s, db):
    poster = Extension()

    def serve(site="depop"):
        return asyncio.run(rc.serve_record(s, db, site, poster, None))
    assert serve() is False and poster.jobs == []           # nothing asked: nothing opened
    assert rc.request_record(db, "depop", "/sellinghub/offers/") == "https://www.depop.com/sellinghub/offers/"
    assert serve("vinted") is False                         # another site's worker leaves it
    assert serve() is True and serve() is False             # read once
    mode, job = poster.jobs[0]
    assert mode == "orders" and job["probe"] is True and job["orders_url"] == "https://www.depop.com/sellinghub/offers/"
    assert "candidates" not in job and job["known"] == []   # the page's own calls are read; no title leaves it
    files = sorted((s.path("db").parent / "relist_probe").glob("depop-*.json"))
    assert len(files) == 1
    kept = json.loads(files[0].read_text(encoding="utf-8"))
    assert "title" not in kept and "rows" not in kept and "status_texts" not in kept
    assert kept["links"] == {"/sellinghub/offers/": 3, "/messages/": 1}              # a buyer's page isn't kept
    assert kept["resources"][0]["json"]["offers"][0] == {"id": 1, "status": "<str>", "is_active": True}
    assert "buyer" not in files[0].read_text(encoding="utf-8")
    rc.request_record(db, "depop", "/sellinghub/", ["https://webapi.depop.com/api/v1/offers/?limit=5"])
    assert serve() is True and poster.jobs[1][1]["candidates"] == ["https://webapi.depop.com/api/v1/offers/?limit=5"]
    with pytest.raises(ValueError):
        rc.request_record(db, "depop", "https://www.vinted.com/inbox")
    assert db.conn.execute("SELECT COUNT(*) FROM events WHERE kind='relist_recorded'").fetchone()[0] == 2


def test_a_job_that_fails_is_said_in_the_file_never_the_workers_end(s, db):
    class Broken(Extension):
        async def _job(self, mode, job, timeout):
            raise RuntimeError("the extension isn't connected")
    rc.request_record(db, "depop", "/sellinghub/")
    assert asyncio.run(rc.serve_record(s, db, "depop", Broken(), None)) is True
    kept = json.loads(next((s.path("db").parent / "relist_probe").glob("depop-*.json")).read_text(encoding="utf-8"))
    assert kept["error"] == "RuntimeError: the extension isn't connected" and kept["asked"]["url"].endswith("/sellinghub/")


BUNDLES = """<html><head><title>Bundles from mary_smith</title></head><body>
<a href="/bundles/sell">Sell</a> <a href="/bundles/shop">Shop</a>
<a href="/bundles/sell/mary_smith">mary_smith's bundle</a> <a href="/closet/mary_smith">mary_smith</a>
<a href="/listing/Tory-Burch-Flats-6701a2b3c4d5e6f708192a3b">Tory Burch Flats</a>
<script>window.__INITIAL_STATE__ = {"$_bundles": {"sell": {"data": [{"buyer": {"username": "mary_smith",
  "full_name": "Mary Smith"}, "posts": [{"id": "6701a2b3c4d5e6f708192a3b", "title": "Tory Burch Flats"}],
  "is_active": true, "post_count": 1}]}}};
  fetch('/vm-rest/users/closet/bundles/sell?count=20');</script></body></html>"""


class BundleSite:
    def __init__(self):
        self.asked = []

    async def handle(self, route):
        path = urlparse(route.request.url).path
        self.asked.append((route.request.method, path))
        if path == "/bundles/sell":
            await route.fulfill(status=200, content_type="text/html; charset=utf-8", body=BUNDLES)
        elif path.startswith("/vm-rest/"):
            await route.fulfill(status=200, content_type="application/json", body=json.dumps(
                {"data": [{"buyer_id": "5f0000000000000000000001", "creator_username": "mary_smith",
                           "posts": [{"id": "6701a2b3c4d5e6f708192a3b"}], "is_active": True, "post_count": 1}]}))
        else:
            await route.fulfill(status=404, content_type="text/html", body="<html><body>Page not found</body></html>")


def test_poshmarks_page_is_read_scrubbed_and_nothing_is_clicked(chrome):  # noqa: F811
    site = BundleSite()
    got = run(chrome, site, lambda ctx: orders.probe_page(ctx, f"{BASE}/bundles/sell", wait_ms=600))
    assert got["http"] == 200 and got["url"] == "/bundles/sell"
    assert {m for m, _ in site.asked} == {"GET"}            # the page and its own call: read, nothing sent
    assert got["links"] == {"/bundles/sell": 1, "/bundles/shop": 1, "/bundles/sell/*": 1, "/closet/*": 1,
                            "/listing/*": 1}
    text = json.dumps(got)
    assert "mary" not in text.lower() and "Tory" not in text and "6701a2b3" not in text      # no name, title or id
    bundle = got["state"]["$_bundles"]["sell"]["data"][0]
    assert bundle == {"buyer": "<scrubbed>", "posts": [{"id": "<str>", "title": "<str>"}], "is_active": True,
                      "post_count": 1}
    assert orders.shapes_only({"display_handle": "mary", "inventory": {"status": "available"}, "n": 3}) == {
        "display_handle": "<str>", "inventory": {"status": "available"}, "n": 3}
    assert [c["url"] for c in got["captured"]] == ["fixture.invalid/vm-rest/users/closet/bundles/sell?count"]
    assert got["captured"][0]["json"]["data"][0]["post_count"] == 1
    missing = run(chrome, site, lambda ctx: orders.probe_page(ctx, f"{BASE}/bundles/other", wait_ms=200))
    assert missing["http"] == 404 and "state_error" in missing
