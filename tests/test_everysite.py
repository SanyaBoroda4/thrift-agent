"""The every-site check (the owner, 2026-11-27 — report 82): every active, unsold item, the sites it should be on
against where it is really live by each site's OWN data; what is missing goes back in line; each ✅ card is edited in
place (never a second one); one private line."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from thrift_agent import crosslist, everysite, photocheck
from thrift_agent.db import DB
from test_crosslist_flow import _item, _settings

NOW = datetime(2026, 11, 27, 6, 0, tzinfo=timezone.utc)


def _live(db, iid, mp, url, posted="2026-11-01T15:00:00+00:00", price=85):
    db.upsert_listing(iid, mp, status="posted", url=url, price=price, posted_at=posted)


def _everywhere(db, n):
    iid = _item(db, n)
    db.set_item(iid, status="posted")
    _live(db, iid, "poshmark", f"https://poshmark.com/listing/Title-{n:024x}")
    _live(db, iid, "depop", f"https://www.depop.com/products/shop-item-{n}-ab12/")
    _live(db, iid, "vinted", f"https://www.vinted.com/items/{1000 + n}")
    _live(db, iid, "ebay", f"https://www.ebay.com/itm/{366000000000 + n}")
    return iid


def _shops(s, db, items, drop=(), complete=True, at=NOW, **extra):
    """Each shop's own list as the poster's bulk read would save it: every recorded listing but `drop` [(item, site)]."""
    out = {}
    for mp in everysite.SHOP_SITES:
        listings = []
        for iid in items:
            row = db.listing(iid, mp)
            if row is None or not row["url"] or (iid, mp) in drop:
                continue
            key = everysite.listing_id_from(mp, row["url"])
            listings.append({"id": key if mp != "depop" else None, "slug": key if mp == "depop" else None,
                             "url": row["url"], "price": row["price"], "sold": False,
                             **({"sku": iid} if mp == "ebay" else {})})
        listings += extra.get(mp, [])
        photocheck.save_shop(s, mp, {"listings": listings, "complete": complete, "source": "test"}, at)
        out[mp] = everysite.load_shop(s, mp, at)
    return out


FOR_SALE = {"for_sale": True, "status": "available", "price": 85.0}


def _with_ebay(s):
    s.data["marketplaces"]["ebay"] = {"enabled": True, "autopublish": True, "location": {"postal_code": "29455"}}


def test_every_item_live_on_all_four_by_the_sites_own_data_and_nothing_waits(tmp_path):
    s = _settings(tmp_path)
    _with_ebay(s)
    db = DB(s.path("db"))
    items = [_everywhere(db, n) for n in (1, 2, 3)]
    table = everysite.check(s, db, _shops(s, db, items), {i: FOR_SALE for i in items})
    assert table["n"] == 3 and table["live"] == {"poshmark": 3, "depop": 3, "vinted": 3, "ebay": 3}
    assert table["waiting"] == [] and table["doubt"] == []
    assert everysite.line(table, {"edited": [], "sent": []}) == (
        "All 3 items: Poshmark 3 · Depop 3 · Vinted 3 · eBay 3 live; 0 cards updated; 0 still waiting.")


def test_a_record_that_says_live_is_no_proof_the_shops_own_list_decides(tmp_path):
    s = _settings(tmp_path)
    _with_ebay(s)
    db = DB(s.path("db"))
    a, b = _everywhere(db, 1), _everywhere(db, 2)
    shops = _shops(s, db, [a, b], drop={(b, "vinted")})
    table = everysite.check(s, db, shops, {a: FOR_SALE, b: {"for_sale": False, "status": "gone", "sold": False}})
    assert table["live"] == {"poshmark": 1, "depop": 2, "vinted": 1, "ebay": 2}
    assert {(i, mp) for i, mp, _how in table["doubt"]} == {(b, "vinted"), (b, "poshmark")}
    cell = table["items"][b]["sites"]["vinted"]
    assert cell["live"] is False and "not in Vinted's own list" in cell["how"]
    assert "Poshmark's own page shows it gone" in table["items"][b]["sites"]["poshmark"]["how"]
    # ... and its card's links to those two aren't working links
    dead = everysite.cards(s, db, table)["dead"]
    assert {(i, mp) for i, mp, _url, _how in dead} == {(b, "vinted"), (b, "poshmark")}


def test_a_shop_not_read_to_its_end_or_not_read_lately_proves_nothing_either_way(tmp_path):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    a = _everywhere(db, 1)
    part = _shops(s, db, [a], drop={(a, "depop")}, complete=False)
    cell = everysite.check(s, db, part, {a: FOR_SALE})["items"][a]["sites"]["depop"]
    assert cell["live"] is None and "didn't reach the shop's end" in cell["how"]
    old = {mp: everysite.load_shop(s, mp, NOW + timedelta(hours=7)) for mp in everysite.SHOP_SITES}
    cell = everysite.check(s, db, old, {a: FOR_SALE})["items"][a]["sites"]["vinted"]
    assert cell["live"] is None and "wasn't read in the last 6 hours" in cell["how"]
    assert everysite.check(s, db, {}, {})["items"][a]["sites"]["poshmark"]["live"] is None   # unreadable ≠ gone


def test_what_should_be_up_and_isnt_and_what_is_left_alone(tmp_path):
    s = _settings(tmp_path)
    _with_ebay(s)
    db = DB(s.path("db"))
    a = _everywhere(db, 1)
    db.upsert_listing(a, "depop", status="queued", url=None, error=None)                     # in line
    db.upsert_listing(a, "vinted", status="failed", url=None,
                      error="Vinted category: no 'Jumpers & sweaters' (offered: …)")           # to go again
    db.upsert_listing(a, "ebay", status="skipped", url=None,
                      error="refused by eBay: used underwear and socks are not allowed")        # a written ban: left
    b = _everywhere(db, 2)
    db.upsert_listing(b, "poshmark", status="delisted",
                      error="gone from Poshmark (its own data: its listing page answers 404) — not relisted")
    db.conn.execute("DELETE FROM listings WHERE item_id=? AND marketplace='ebay'", (b,))
    db.conn.execute("UPDATE listings SET posted_at='2026-10-05T15:00:00+00:00' WHERE item_id=?", (b,))
    table = everysite.check(s, db, _shops(s, db, [a, b]), {a: FOR_SALE})
    sites = table["items"][a]["sites"]
    assert sites["depop"]["should"] and sites["vinted"]["should"] and not sites["ebay"]["should"]
    assert {(i, mp) for i, mp, _w in table["waiting"]} == {(a, "depop"), (a, "vinted")}
    gone, early = table["items"][b]["sites"]["poshmark"], table["items"][b]["sites"]["ebay"]
    assert not gone["should"] and "never relisted by itself" in gone["why"]
    assert not early["should"] and "before the eBay backfill's start (2026-10-13)" in early["why"]
    done = everysite.apply(s, db, table, pace=0)
    assert done["requeued"] == [(a, "vinted")]                     # the failed one back in line; the queued one as it is
    assert db.listing(a, "vinted")["status"] == "queued" and db.listing(a, "ebay")["status"] == "skipped"
    assert db.listing(b, "poshmark")["status"] == "delisted"
    text = everysite.line(table, done)
    assert "2 still waiting (Depop: in line · Vinted: failed, tried again by itself)." in text
    assert text.endswith(" Left as they are: 1 listing its site no longer has (deleted by you, or removed by it) · "
                         "1 item shared before the eBay backfill's start · 1 left out for a rule of its site.")


def test_a_listing_found_on_the_site_but_not_recorded_is_reported_never_posted_again(tmp_path):
    s = _settings(tmp_path)
    _with_ebay(s)
    db = DB(s.path("db"))
    a = _everywhere(db, 1)
    db.upsert_listing(a, "ebay", status="failed", url=None, error="no answer from eBay")
    shops = _shops(s, db, [a], ebay=[{"id": "366999", "url": "https://www.ebay.com/itm/366999", "sku": a,
                                      "sold": False}])
    table = everysite.check(s, db, shops, {a: FOR_SALE})
    cell = table["items"][a]["sites"]["ebay"]
    assert cell["found"] == "https://www.ebay.com/itm/366999" and "not recorded" in cell["why"]
    done = everysite.apply(s, db, table, pace=0)
    assert done["requeued"] == [] and db.listing(a, "ebay")["status"] == "failed"     # never a second listing
    assert "found there but not recorded" in everysite.line(table, done)


def test_cards_are_edited_in_place_never_sent_again_and_an_item_without_one_gets_its_one_card(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    said = []
    monkeypatch.setattr(crosslist.notify, "group", lambda text, **k: said.append(text) or True)
    monkeypatch.setattr(crosslist.notify, "say", lambda text, **k: True)
    a, b = _everywhere(db, 1), _everywhere(db, 2)
    for mp in ("depop", "vinted", "ebay"):                          # a's card went out when only Poshmark was live
        db.conn.execute("UPDATE listings SET status='queued' WHERE item_id=? AND marketplace=?", (a, mp))
    assert crosslist.announce(s, db, a) and len(said) == 1
    for mp in ("depop", "vinted", "ebay"):
        db.conn.execute("UPDATE listings SET status='posted' WHERE item_id=? AND marketplace=?", (a, mp))
    table = everysite.check(s, db, _shops(s, db, [a, b]), {a: FOR_SALE, b: FOR_SALE})
    state = everysite.cards(s, db, table)
    assert state["stale"] == [a] and state["none"] == [b] and state["dead"] == []
    done = everysite.apply(s, db, table, pace=0)
    assert done["edited"] == [a] and done["sent"] == [b]
    text = crosslist.card_row(db, a)["text"]
    assert all(db.listing(a, mp)["url"] in text for mp in ("poshmark", "depop", "vinted"))
    assert len([r for r in db.conn.execute("SELECT 1 FROM outbox WHERE kind='posted'")]) == 2   # one card an item
    again = everysite.apply(s, db, everysite.check(s, db, _shops(s, db, [a, b]), {a: FOR_SALE, b: FOR_SALE}), pace=0)
    assert again["edited"] == [] and again["sent"] == []            # run again: nothing twice
    assert everysite.line(table, done).startswith("All 2 items: Poshmark 2 · Depop 2 · Vinted 2 · eBay 2 live; "
                                                  "2 cards updated; 0 still waiting")


def test_a_card_never_links_to_a_listing_its_site_no_longer_has(tmp_path):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    a = _everywhere(db, 1)
    assert db.listing(a, "vinted")["url"] in crosslist.card_text(s, db, a)
    db.upsert_listing(a, "vinted", status="delisted",
                      error="gone from Vinted (its own data: GET /api/v2/items/1001/details answers 404) — not relisted")
    text = crosslist.card_text(s, db, a)
    assert db.listing(a, "vinted")["url"] not in text and "Vinted" not in text      # a dead link is no link
    assert db.listing(a, "poshmark")["url"] in text


def test_listings_on_a_site_that_no_record_of_ours_holds_are_counted_and_left_alone(tmp_path):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    a = _everywhere(db, 1)
    hers = [{"id": "777", "url": "https://www.vinted.com/items/777", "title": "Her own listing", "price": "12"},
            {"id": "778", "url": "https://www.vinted.com/items/778", "title": "Sold long ago", "is_closed": True}]
    shops = _shops(s, db, [a], vinted=hers)
    assert everysite.strangers(db, "vinted", shops["vinted"]) == 1          # the closed one isn't live
    assert everysite.strangers(db, "depop", shops["depop"]) == 0
    assert everysite.strangers(db, "ebay", {"fresh": False}) is None
    table = everysite.check(s, db, shops, {a: FOR_SALE})
    assert table["waiting"] == [] and table["doubt"] == []                   # hers never counts against ours


def test_only_active_unsold_items_are_checked(tmp_path):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    a, sold, test, dropped = (_everywhere(db, n) for n in (1, 2, 3, 4))
    db.upsert_listing(sold, "depop", status="sold")
    db.conn.execute("UPDATE items SET test=1 WHERE id=?", (test,))
    db.set_item(dropped, status="dropped")
    assert everysite.active_items(db) == [a]


def test_the_poster_s_bulk_read_keeps_each_shop_s_own_list_beside_the_db(tmp_path):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    a = _everywhere(db, 1)

    class Shop:
        def available(self):
            return True

        async def read_shop(self):
            return {"listings": [{"id": "1001", "title": "T", "price": "85", "is_closed": False}], "complete": True,
                    "source": "wardrobe", "pages": 1, "total": 1}

    class Down(Shop):
        async def read_shop(self):
            return {"error": "find: no answer"}
    asyncio.run(photocheck.bulk_reads(s, db, {"vinted": Shop(), "depop": Down()}, ["vinted", "depop"], NOW))
    saved = json.loads((everysite.shops_dir(s) / "vinted.json").read_text(encoding="utf-8"))
    assert saved["complete"] is True and saved["listings"][0]["id"] == "1001" and saved["at"].startswith("2026-11-27")
    assert not (everysite.shops_dir(s) / "depop.json").exists()      # a read that failed keeps nothing
    shop = everysite.load_shop(s, "vinted", NOW)
    assert shop["fresh"] and everysite.shop_state("vinted", db.listing(a, "vinted"), shop)["live"] is True


def test_poshmark_is_read_one_public_page_a_listing_and_an_unreadable_page_is_never_gone(tmp_path):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    a, b = _everywhere(db, 1), _everywhere(db, 2)
    asked = []

    def get(url):
        asked.append(url)
        if url.endswith(f"{2:024x}"):
            raise OSError("no route")
        return FOR_SALE
    posh = everysite.read_poshmark(db, [a, b], pace=0, get=get)
    assert asked == [db.listing(a, "poshmark")["url"], db.listing(b, "poshmark")["url"]]
    assert posh == {a: FOR_SALE, b: None}
    assert everysite.posh_state(posh[b])["live"] is None
