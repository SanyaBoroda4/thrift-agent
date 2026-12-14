"""WO74 §9: the day Poshmark lifts a restriction, `thrift posh-restore` puts right what the restriction made the agent
record — rows `delisted` as "gone" while every listing answered 404 (hidden, not gone). Her closet is read first: still
restricted → nothing more is read; for sale and not sold → posted again; for sale but sold elsewhere → never restored,
named to come off Poshmark first; 404 → really gone."""
from __future__ import annotations

import json

from test_crosslist_flow import _settings

from thrift_agent import poshrestore, postcheck
from thrift_agent.db import DB

USER = "hershop"
POSH = postcheck.POSH
GONE = "gone from Poshmark (its own data: its listing page answers 404) — not relisted"
AFTER = "2026-12-09T03:00:00+00:00"          # recorded during the restriction
BEFORE = "2026-11-20T03:00:00+00:00"         # an ordinary gone listing from before it


def _page(state: dict) -> str:
    return f"<html><head><script>window.__INITIAL_STATE__ = {json.dumps(state)};</script></head><body></body></html>"


class Poshmark:
    def __init__(self, user_status="active", closet_rows=3, listings=None, down=(), shown=()):
        self.user_status, self.closet_rows, self.shown = user_status, closet_rows, list(shown)
        self.listings = listings or {}                 # lid -> inventory status, or None (404)
        self.down, self.asked = set(down), []

    def __call__(self, url):
        self.asked.append(url)
        path = url.split("poshmark.com", 1)[-1]
        if path.startswith(f"/closet/{USER}"):
            state = {"$_closet": {"closetUserInfo": {"data": {"status": self.user_status}},
                                  "listingsPostData": {"data": [{"id": f"{n:024x}", "title": "x"}
                                                                for n in range(self.closet_rows)]
                                                       + [{"id": lid, "title": "y"} for lid in self.shown]}}}
            return 200, _page(state), url
        lid = path.rsplit("/", 1)[-1]
        if lid in self.down:
            return None, "", url
        inv = self.listings.get(lid)
        if inv is None:
            return 404, "Not Found", url
        details = {"id": lid, "title": f"Listing {lid[-4:]}", "price_amount": {"val": "40"},
                   "inventory": {"status": inv}, "status": "published"}
        return 200, _page({"$_listing_details": {"listingDetails": details}}), f"{POSH}/listing/Listing-{lid}"


def _lid(n: int) -> str:
    return f"6b0{n:021x}"


def _row(db: DB, iid: str, lid: str, status="delisted", error=GONE, at=AFTER, mp="poshmark"):
    db.upsert_listing(iid, mp, status=status, url=f"{POSH}/listing/Some-Title-{lid}", listing_id=lid, error=error,
                      posted_at="2026-11-01T00:00:00+00:00")
    db.conn.execute("UPDATE listings SET updated_at=? WHERE item_id=? AND marketplace=?", (at, iid, mp))


def _db(tmp_path):
    s = _settings(tmp_path)
    return DB(s.path("db"))


def test_still_restricted_nothing_more_is_read_and_nothing_changes(tmp_path):
    db = _db(tmp_path)
    _row(db, "i_a", _lid(1))
    site = Poshmark(user_status="restricted", listings={_lid(1): "available"})
    p = poshrestore.plan(db, USER, get=site, sleep=lambda s: None)
    assert p.account == "restricted" and len(site.asked) == 1            # the closet only, no listing page
    assert poshrestore.apply(db, p) == 0
    assert db.listing("i_a", "poshmark")["status"] == "delisted"
    assert "nothing done" in poshrestore.line(p) and "restricted" in poshrestore.line(p)


def test_an_empty_closet_or_no_answer_reads_nothing_more(tmp_path):
    db = _db(tmp_path)
    _row(db, "i_a", _lid(1))
    for site in (Poshmark(closet_rows=0, listings={_lid(1): "available"}),):
        p = poshrestore.plan(db, USER, get=site, sleep=lambda s: None)
        assert p.account == "empty" and len(site.asked) == 1
    p = poshrestore.plan(db, USER, get=lambda url: (None, "", url), sleep=lambda s: None)
    assert p.account == "unread" and not p.restore


def test_after_the_reinstatement_each_row_read_again_one_at_a_time(tmp_path):
    db = _db(tmp_path)
    _row(db, "i_live", _lid(1))                                          # for sale again, not sold → posted
    _row(db, "i_sold", _lid(2), error=None)                              # the take-down's "gone already" row
    _row(db, "i_sold", _lid(9), status="sold", mp="depop", error=None)   # … the item sold on Depop
    _row(db, "i_404", _lid(3))                                           # really gone
    _row(db, "i_nfs", _lid(4))                                           # her Not for Sale
    _row(db, "i_down", _lid(5))                                          # no answer
    _row(db, "i_old", _lid(6), at=BEFORE)                                # gone before the restriction: not a candidate
    site = Poshmark(listings={_lid(1): "available", _lid(2): "available", _lid(4): "not_for_sale",
                              _lid(6): "available"}, down={_lid(5)}, shown=[_lid(1), _lid(2), _lid(6)])
    waits = []
    p = poshrestore.plan(db, USER, get=site, sleep=waits.append, pace=4.0)
    assert p.account == "ok"
    assert [i for i, _ in p.restore] == ["i_live"]
    assert [(i, how) for i, _, how in p.first_down] == [("i_sold", "sold on Depop")]
    assert [i for i, _ in p.gone] == ["i_404"]
    assert [i for i, _, _ in p.left] == ["i_nfs"]
    assert [i for i, _, _ in p.unknown] == ["i_down"]
    assert not any(_lid(6) in u for u in site.asked)                     # the old gone row isn't read
    # WO74 §8: her closet read first (one page here) — what it shows for sale needs no read of its own; the other
    # three listing pages one at a time: 1 wait before the closet's read, 2 between the three
    assert [u.split("poshmark.com", 1)[-1] for u in site.asked] == [
        f"/closet/{USER}?sort_by=added_desc", f"/closet/{USER}?sort_by=added_desc",
        f"/listing/{_lid(3)}", f"/listing/{_lid(5)}", f"/listing/{_lid(4)}"]        # the rows' order: by item id
    assert waits == [4.0] * 3
    assert poshrestore.apply(db, p) == 1
    row = db.listing("i_live", "poshmark")
    assert row["status"] == "posted" and row["error"] is None and row["posted_at"] == "2026-11-01T00:00:00+00:00"
    assert row["url"].endswith(_lid(1))
    for iid in ("i_sold", "i_404", "i_nfs", "i_down"):
        assert db.listing(iid, "poshmark")["status"] == "delisted"       # never restored: sold / gone / hers / unknown
    assert db.conn.execute("SELECT COUNT(*) FROM events WHERE kind='posh_restored'").fetchone()[0] == 1
    text = poshrestore.line(p)
    assert "TAKE OFF POSHMARK FIRST" in text and "i_sold" in text and "sold on Depop" in text


def test_a_sale_take_down_marks_the_item_sold_even_without_a_sold_row(tmp_path):
    db = _db(tmp_path)
    _row(db, "i_t", _lid(7), error=None)
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, status, fetched_at) VALUES "
                    "('t1', 'i_t', 'poshmark', 'done', '2026-12-10T02:05:41+00:00')")
    p = poshrestore.plan(db, USER, get=Poshmark(listings={_lid(7): "available"}), sleep=lambda s: None)
    assert not p.restore and [i for i, _, _ in p.first_down] == ["i_t"]


def test_a_take_down_that_ended_before_the_restriction_was_a_cancelled_sale_relisted(tmp_path):
    """Live 2026-12-13: the Seven Wonders top and the Edikted dress sold in November, the sales were cancelled and both
    relisted everywhere; the restriction hid their Poshmark listings. Their old take-downs (done Nov 7 / Nov 13) are
    no sale now: restored, never "take off Poshmark first". An old take-down still open is still a sale."""
    db = _db(tmp_path)
    _row(db, "i_relisted", _lid(1), error=None)
    _row(db, "i_open", _lid(2), error=None)
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, status, fetched_at) VALUES "
                    "('t1', 'i_relisted', 'poshmark', 'done', '2026-11-07T21:04:56+00:00'), "
                    "('t2', 'i_relisted', 'vinted', 'done', '2026-11-09T05:59:42+00:00'), "
                    "('t3', 'i_open', 'vinted', 'pending', '2026-11-20T05:00:00+00:00')")
    p = poshrestore.plan(db, USER, get=Poshmark(shown=[_lid(1), _lid(2)]), sleep=lambda s: None)
    assert [i for i, _ in p.restore] == ["i_relisted"]
    assert [(i, how) for i, _, how in p.first_down] == [("i_open", "a sale's take-down (from Vinted)")]
