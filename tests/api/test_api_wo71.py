"""WO71 (the owner, 2026-11-27): an item unsold 14 days after it is live everywhere gets ONE 10% cut; unsold at day 30 it
is DELETED on every site and posted again as a NEW listing at her own price, and the cycle starts over. The Mac does
it; thrift-api's part:

1. `GET /ebay/relist-check?listing_id=` — the Mac's question before it ends one of its own eBay listings: the Best
   Offers still open on it and the month's listings against the free ones. Counts only; what can't be read is null,
   never 0; nothing of a buyer is read, kept, logged or returned.
2. the 9 PM line's " · N relisted", from the Mac's heartbeat.
3. the mirror through a relist — a listing row passes posted (listing A) → queued (no address, "relisting: …") →
   posted (listing B): no net calls it missing or failed, no repost is asked; a sale of the NEW listing is the item's,
   a LATE sale of the OLD one too (its address is kept), and then the new listing comes down with the others; a sale
   while a row waits for its relist stops it; the dashboard, the day's count and the shipping list follow the listing
   that is (or was) really there.

Fri 2026-11-27 is EST (UTC−5)."""
import json
import logging
import xml.etree.ElementTree as ET
from datetime import timedelta

import pytest
from apitools import (DEPOP_ID, IDS, ITEM, POSH_ID, TITLE, URLS, VINTED_ID, call, depop_sale, posh_sale, tasks, texts, utc,
                      vinted_sale)
from ebayfake import BUYER_ID, LISTING, PRIVATE, _ok, beat, connect, everything, order

from thrift_api import core, dashboard, ebay, match, orders, relistcheck, shiplist, stalls, timers, watch
from thrift_api.util import iso

MINUTE, HOUR, DAY = timedelta(minutes=1), timedelta(hours=1), timedelta(days=1)
T = utc(2026, 11, 27, 20, 0)                      # Fri Nov 27, 3:00 PM in New York
LISTED = utc(2026, 10, 27, 16, 0)                 # live everywhere since Tue Oct 27: day 30 has come
CORE = ("poshmark", "depop", "vinted")
SITES4 = (*CORE, "ebay")
RELISTING = "relisting: cycle 1 — the old listing was deleted, the new one is on its way"
# the listings before the relist (A: apitools' and ebayfake's) and after it (B)
URLS_A = {**URLS, "ebay": f"https://www.ebay.com/itm/{LISTING}"}
IDS_A = {**IDS, "ebay": LISTING}
IDS_B = {"poshmark": "6744bb11cc22dd33ee44ff66", "depop": "thriftshop-lacoste-tee-white-size-m",
         "vinted": "7099999999", "ebay": "325000000777"}
URLS_B = {"poshmark": f"https://poshmark.com/listing/Lacoste-Tee-White-size-M-{IDS_B['poshmark']}",
          "depop": f"https://www.depop.com/products/{IDS_B['depop']}/",
          "vinted": f"https://www.vinted.com/items/{IDS_B['vinted']}-lacoste-tee-white",
          "ebay": f"https://www.ebay.com/itm/{IDS_B['ebay']}"}
MAC_SITES = {"sites": "poshmark,depop,vinted"}


@pytest.fixture
def live(db, monkeypatch, no_quiet_hours):
    monkeypatch.setenv("SALES_MODE", "live")
    core.put_setting(db, "go_live_at", "2026-10-01T00:00:00+00:00")


@pytest.fixture
def shop(db, live, fake_ebay, sent):
    """eBay connected (the consent given now), the item live on all four sites."""
    assert connect(db, now=T)[0] == 200
    listed(db, SITES4)
    fake_ebay.listing(LISTING)
    sent.clear()
    return fake_ebay


def first_listings(item: str = ITEM) -> tuple[dict, dict]:
    """(the addresses, the ids) of an item's first listings — ITEM's are apitools' and ebayfake's; another item's are
    its own, made from its id's last six."""
    if item == ITEM:
        return URLS_A, IDS_A
    tail = item[-6:]
    ids = {"poshmark": tail * 4, "depop": f"thriftshop-item-{tail}", "vinted": str(7_100_000_000 + int(tail, 16) % 10 ** 8),
           "ebay": str(326_000_000_000 + int(tail, 16) % 10 ** 8)}
    return ({"poshmark": f"https://poshmark.com/listing/Item-{ids['poshmark']}",
             "depop": f"https://www.depop.com/products/{ids['depop']}/",
             "vinted": f"https://www.vinted.com/items/{ids['vinted']}-item",
             "ebay": f"https://www.ebay.com/itm/{ids['ebay']}"}, ids)


def listed(db, sites=CORE, item=ITEM, title=TITLE, priced_at=LISTED, price=50, at=LISTED):
    """The item priced and live on `sites` since `at` (listing A on each), as the Mac's /sync mirrors it."""
    urls, ids = first_listings(item)
    core.sync(db, {"items": [{"id": item, "title": title, "price": price, "status": "posted", "priced": True,
                              "priced_at": iso(priced_at), "created_at": iso(priced_at), "all_live_at": iso(at),
                              "drop_stage": 0, "updated_at": iso(at)}],
                   "listings": [{"item_id": item, "marketplace": site, "status": "posted", "url": urls[site],
                                 "listing_id": ids[site], "sku": item if site in ("depop", "ebay") else None,
                                 "price": price, "posted_at": iso(at), "updated_at": iso(at)} for site in sites]}, at)


def gone(db, site, at, item=ITEM, **fields):
    """The relist's first step on one site: the old listing deleted, the row queued with no address."""
    core.sync(db, {"listings": [{"item_id": item, "marketplace": site, "status": "queued", "url": None,
                                 "listing_id": None, "error": RELISTING, "posted_at": iso(LISTED),
                                 "updated_at": iso(at), **fields}]}, at)


def up_again(db, site, at, item=ITEM, **fields):
    """… and its second: the new listing (B) live, its own posted_at."""
    core.sync(db, {"listings": [{"item_id": item, "marketplace": site, "status": "posted", "url": URLS_B[site],
                                 "listing_id": IDS_B[site], "error": None, "posted_at": iso(at), "updated_at": iso(at),
                                 **fields}]}, at)


def listing(db, site, item=ITEM) -> dict:
    return db.one("SELECT * FROM listings WHERE item_id = ? AND marketplace = ?", (item, site))


def mac_tasks(db, at) -> dict:
    status, body, _ = call(db, "GET", "/tasks", query=MAC_SITES, now=at)
    assert status == 200, body
    return body


def check(db, at=T, listing_id: str | None = LISTING) -> dict:
    status, body, _ = call(db, "GET", "/ebay/relist-check", query={"listing_id": listing_id} if listing_id else {},
                           now=at)
    assert status == 200, body
    return body


def stamp(moment) -> str:
    return iso(moment).replace("+00:00", ".000Z")


def offers_answer(inner: str) -> bytes:
    return _ok("GetBestOffers", inner)


# --- 1. GET /ebay/relist-check ---------------------------------------------------------------------------------------

def test_no_open_offer_and_the_months_listings_against_the_free_ones(shop, db):
    shop.month_listings = 61
    assert check(db) == {"listing_id": LISTING, "pending_offers": 0, "offers_error": None,
                         "free": {"used": 61, "limit": 250, "error": None}}
    assert [what for name, what in shop.calls if name == "trading"] == ["GetBestOffers", "GetSellerList"]
    # the month is eBay's, Pacific time: November began at 00:00 PDT (its clocks went back two hours later)
    assert shop.seller_lists == [("2026-11-01T07:00:00.000Z", "2026-11-27T20:00:00.000Z")]
    sent_xml = [r["body"] for r in shop.requests if r["headers"].get("X-EBAY-API-CALL-NAME") == "GetBestOffers"][0]
    assert f"<ItemID>{LISTING}</ItemID><BestOfferStatus>Active</BestOfferStatus>".encode() in sent_xml


def test_the_month_begins_at_midnight_pacific():
    assert relistcheck.month_start(utc(2026, 11, 27, 20, 0)) == utc(2026, 11, 1, 7, 0)       # PDT that night
    assert relistcheck.month_start(utc(2026, 12, 1, 7, 59)) == utc(2026, 11, 1, 7, 0)        # still Nov 30 in LA
    assert relistcheck.month_start(utc(2026, 12, 1, 8, 0)) == utc(2026, 12, 1, 8, 0)         # PST
    assert relistcheck.month_start(utc(2026, 7, 4, 12, 0)) == utc(2026, 7, 1, 7, 0)


def test_open_offers_are_counted_and_nothing_of_a_buyer_leaves_ebays_answer(shop, db, sent, caplog):
    shop.offers[LISTING] = ["Pending", "Declined", "Pending", "Expired", "Retracted"]
    with caplog.at_level(logging.DEBUG):
        status, body, _ = call(db, "GET", "/ebay/relist-check", query={"listing_id": LISTING}, now=T)
    assert status == 200 and body["pending_offers"] == 2 and body["offers_error"] is None
    assert set(body) == {"listing_id", "pending_offers", "offers_error", "free"}             # counts, nothing else
    for text in (json.dumps(body), everything(db), caplog.text, " ".join(texts(sent))):
        assert BUYER_ID not in text and not any(p in text for p in PRIVATE)


@pytest.mark.parametrize("statuses, count", [
    (["Pending"], 1), (["Active", "Countered", "Accepted", "PendingBuyerPayment", "PendingBuyerConfirmation"], 5),
    (["Declined", "Expired", "Retracted", "AdminEnded"], 0), (["SomeNewWord"], 1)])
def test_an_offer_is_open_unless_ebay_says_it_is_over(statuses, count):
    """Only a status that plainly ends an offer takes it out of the count: an unknown word, or none, counts."""
    offers = "".join(f"<BestOffer><Status>{s}</Status></BestOffer>" for s in statuses)
    root = ET.fromstring(f"<R><BestOfferArray>{offers}</BestOfferArray><Item><ItemID>{LISTING}</ItemID></Item></R>")
    assert relistcheck.open_offers(root, LISTING) == count
    bare = ET.fromstring("<R><BestOfferArray><BestOffer><BestOfferID>1</BestOfferID></BestOffer></BestOfferArray></R>")
    assert relistcheck.open_offers(bare, LISTING) == 1                                # no Status: open


def test_offers_grouped_by_item_count_only_this_listings():
    def group(item, n):
        return (f"<ItemBestOffers><Item><ItemID>{item}</ItemID></Item><BestOfferArray>"
                + "<BestOffer><Status>Pending</Status></BestOffer>" * n + "</BestOfferArray></ItemBestOffers>")
    root = ET.fromstring(f"<R><ItemBestOffersArray>{group('330000000009', 3)}{group(LISTING, 1)}</ItemBestOffersArray></R>")
    assert relistcheck.open_offers(root, LISTING) == 1
    with pytest.raises(relistcheck.Unreadable):                                       # her other listing's only
        relistcheck.open_offers(ET.fromstring(f"<R><ItemBestOffersArray>{group('330000000009', 3)}"
                                              "</ItemBestOffersArray></R>"), LISTING)


def test_ebays_own_no_best_offers_error_is_zero_and_no_other_error_is(shop, db):
    shop.no_offers_code = relistcheck.NO_OFFERS[0]
    assert check(db)["pending_offers"] == 0
    shop.offers_errors = ["10007"]                                                    # an internal error: not "none"
    got = check(db)
    assert (got["pending_offers"], got["offers_error"]) == (None, "GetBestOffers: eBay error 10007")
    shop.offers_errors = [relistcheck.NO_OFFERS[0], "10007"]                          # "none" and something else
    assert check(db)["pending_offers"] is None
    assert check(db)["free"]["error"] is None                                         # the month's count still came


@pytest.mark.parametrize("answer, why", [
    (b"busy", "GetBestOffers: an answer that isn't XML"),
    (b"<html>busy</html>", "GetBestOffers: eBay error unnamed"),
    (offers_answer(""), "GetBestOffers: an answer without the item or its offers"),
    (offers_answer("<BestOfferArray/><Item><ItemID>330000000009</ItemID></Item>"),
     "GetBestOffers answered about another item"),
    (offers_answer(f"<BestOfferArray/><Item><ItemID>{LISTING}</ItemID></Item><PaginationResult><TotalNumberOfPages>2"
                   "</TotalNumberOfPages><TotalNumberOfEntries>30</TotalNumberOfEntries></PaginationResult>"),
     "GetBestOffers: offers on a page that wasn't read"),
    (offers_answer("").replace(b"<Ack>Success</Ack>", b"<Ack>PartialFailure</Ack>"), "GetBestOffers: eBay error unnamed"),
])
def test_an_answer_of_another_shape_is_never_read_as_none(shop, db, answer, why):
    shop.offers_xml = answer
    got = check(db)
    assert (got["pending_offers"], got["offers_error"]) == (None, why)
    assert got["free"] == {"used": 0, "limit": 250, "error": None}


def test_ebay_away_or_refusing_is_null_with_its_reason_never_an_http_error(shop, db):
    shop.down = True
    got = check(db)
    assert got == {"listing_id": LISTING, "pending_offers": None, "offers_error": "eBay couldn't be reached (OSError)",
                   "free": {"used": None, "limit": 250, "error": "eBay couldn't be reached (OSError)"}}
    shop.down, shop.trading_status = False, 503
    assert check(db)["offers_error"] == "HTTP 503" and check(db)["free"]["error"] == "HTTP 503"
    shop.trading_status = 401                                  # the token eBay gave is refused: the next ask mints another
    assert check(db)["pending_offers"] is None and core.setting(db, ebay.TOKEN + "user") is None
    shop.trading_status, minted = 200, shop.minted
    assert check(db)["pending_offers"] == 0 and shop.minted == minted + 1


def test_without_a_consent_or_without_ebay_at_all_the_answer_is_null(db, live, fake_ebay):
    got = check(db)                                            # eBay set up, the owner never agreed
    assert (got["pending_offers"], got["offers_error"], got["free"]["used"], got["free"]["error"]) == (
        None, "not connected", None, "not connected")
    assert fake_ebay.calls == []


def test_without_ebay_set_up_the_answer_is_null(db, live):
    got = check(db)
    assert got == {"listing_id": LISTING, "pending_offers": None, "offers_error": "eBay is not set up",
                   "free": {"used": None, "limit": 250, "error": "eBay is not set up"}}


def test_the_months_count_failing_leaves_the_offers_answer_alone(shop, db):
    shop.offers[LISTING] = ["Pending"]
    shop.seller_list_errors = ["21916984"]
    got = check(db)
    assert got["pending_offers"] == 1 and got["free"] == {"used": None, "limit": 250,
                                                          "error": "GetSellerList: eBay error 21916984"}


def test_the_free_listings_a_month_are_250_or_the_setting(shop, db, monkeypatch):
    monkeypatch.setenv("EBAY_FREE_LISTINGS", "1000")
    assert check(db)["free"]["limit"] == 1000
    beat(db, T, free_used=12, free_month="2026-11")
    assert ebay.free_line(db, T) == " eBay: 12 of 1000 free listings used this month."        # the 9 PM line too
    monkeypatch.setenv("EBAY_FREE_LISTINGS", "plenty")
    assert check(db)["free"]["limit"] == 250


def test_a_listing_id_is_required_and_only_an_ebay_item_id_is_asked_about(shop, db):
    status, body, _ = call(db, "GET", "/ebay/relist-check", now=T)
    assert status == 400 and body == {"error": "listing_id is required"} and shop.count("trading") == 0
    got = check(db, listing_id="i_261001_abc123")
    assert (got["pending_offers"], got["offers_error"]) == (None, "not an eBay item id")
    assert [what for name, what in shop.calls if name == "trading"] == ["GetSellerList"]      # never GetBestOffers
    status, _, headers = call(db, "POST", "/ebay/relist-check", {"listing_id": LISTING}, now=T)
    assert status == 405 and headers["Allow"] == "GET"


# --- 2. the 9 PM line ------------------------------------------------------------------------------------------------

NINE = utc(2026, 11, 28, 2, 5)                    # Fri Nov 27, 9:05 PM in New York


def mac_beat(db, at, **parts):
    core.heartbeat(db, "mac", {"quiet": {"enabled": False}, **parts}, at)


def test_the_evening_line_says_how_many_items_were_relisted(db, live, sent):
    listed(db)
    for site in CORE:                                                     # relisted today: a new listing on each site
        gone(db, site, T)
        up_again(db, site, T + 5 * MINUTE)
    listed(db, item="i_261127_aaaaaa", title="Zara Moto Jacket", priced_at=T, at=T + HOUR)   # shared and posted today
    mac_beat(db, NINE - 5 * MINUTE, relists={"today": 1, "running": 2}, questions={"sizes": 0, "day": "2026-11-27"})
    line = watch.evening_line(db, NINE, "live")
    # its second line counts the day's own posts: a listing posted in place of an earlier one is not one of them
    assert line == ("📊 Today: 0 shares → 1 item, 1 live on all 3 sites with all photos · 1 relisted. "
                    "❓ Questions today: 0.\n"
                    "Today: 0 shared · 1 priced · 1 posted on Poshmark, 1 Depop, 1 Vinted · 0 waiting")
    assert texts(sent, "ops") == [line]
    assert call(db, "GET", "/health", now=NINE)[1]["relists"] == {"today": 1, "running": 2}


@pytest.mark.parametrize("relists, said", [
    ({"today": 7, "running": 0}, " · 7 relisted"), ({"today": 0, "running": 3}, ""), (None, ""), ({"running": 1}, ""),
    ({"today": True}, ""), ({"today": "7"}, ""), ({"today": -1}, ""), ("many", ""),
    ({"today": 7, "day": "2026-11-27"}, " · 7 relisted"), ({"today": 7, "day": "2026-11-26"}, "")])
def test_relisted_is_said_only_when_the_heartbeat_names_some_for_today(db, relists, said):
    mac_beat(db, NINE - 5 * MINUTE, **({} if relists is None else {"relists": relists}))
    assert watch.relisted_line(db, "2026-11-27") == said


def test_a_mac_silent_since_yesterday_says_nothing_of_today(db):
    mac_beat(db, NINE - DAY, relists={"today": 7, "running": 0})          # Thursday's count
    assert watch.relisted_line(db, "2026-11-27") == ""
    assert watch.relisted_line(db, "2026-11-26") == " · 7 relisted"
    assert watch.relists(db) == {"today": 7, "running": 0}                 # /health: its last word, as it said it


def test_health_shows_no_relists_for_a_mac_that_says_none(db):
    assert call(db, "GET", "/health", now=T)[1]["relists"] == {}
    mac_beat(db, T, relists={"today": "x", "running": 2, "more": [1]})
    assert call(db, "GET", "/health", now=T)[1]["relists"] == {"running": 2}


# --- 3. the mirror through a relist ------------------------------------------------------------------------------------

def test_sync_keeps_the_address_a_row_held_before_its_relist(db, live):
    listed(db)
    gone(db, "poshmark", T)
    row = listing(db, "poshmark")
    assert (row["status"], row["url"], row["listing_id"], row["error"]) == ("queued", None, None, RELISTING)
    assert match.former(row["former"]) == [{"listing_id": POSH_ID, "url": URLS["poshmark"], "until": iso(T)}]
    up_again(db, "poshmark", T + 5 * MINUTE)
    row = listing(db, "poshmark")
    assert (row["status"], row["listing_id"], row["posted_at"]) == ("posted", IDS_B["poshmark"], iso(T + 5 * MINUTE))
    assert [f["listing_id"] for f in match.former(row["former"])] == [POSH_ID]                # A is still known
    assert listing(db, "depop")["former"] is None and listing(db, "vinted")["former"] is None   # untouched rows


def test_the_same_listing_written_another_way_is_no_former_one(db, live):
    listed(db)
    # Poshmark's address follows its title (another slug before the same id); a status change; an older record
    core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": "poshmark", "status": "posted",
                                 "url": f"https://poshmark.com/listing/Lacoste-Tee-{POSH_ID}",
                                 "updated_at": iso(T)}]}, T)
    core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": "depop", "status": "delisted",
                                 "updated_at": iso(T)}]}, T)
    core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": "vinted", "status": "queued", "url": None,
                                 "listing_id": None, "updated_at": iso(LISTED - HOUR)}]}, T)   # older: changes nothing
    assert [listing(db, site)["former"] for site in CORE] == [None, None, None]
    assert listing(db, "vinted")["listing_id"] == VINTED_ID
    # a row that holds an old listing again (the site restored it): no longer a former one — the one it replaced is
    gone(db, "vinted", T)
    up_again(db, "vinted", T + MINUTE)
    core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": "vinted", "status": "posted", "url": URLS["vinted"],
                                 "listing_id": VINTED_ID, "updated_at": iso(T + HOUR)}]}, T + HOUR)
    assert [f["listing_id"] for f in match.former(listing(db, "vinted")["former"])] == [IDS_B["vinted"]]


@pytest.mark.parametrize("site", CORE)
def test_a_sale_of_the_new_listing_is_the_items(db, live, sent, site):
    listed(db)
    gone(db, site, T)
    up_again(db, site, T + 5 * MINUTE)
    at = T + HOUR
    mail = {"poshmark": lambda: posh_sale("m-1", url=URLS_B["poshmark"], date=stamp(at)),
            "depop": lambda: depop_sale("m-1", sku=f"{ITEM}-r1", date=stamp(at)),          # the relisted listing's SKU
            "vinted": lambda: vinted_sale("m-1", url=URLS_B["vinted"], ship_by="Dec 2", date=stamp(at))}[site]()
    mail["text"] = mail["text"].replace(URLS["depop"], URLS_B["depop"])                   # … and its own address
    out = core.process_email(db, mail, at + MINUTE)
    assert (out["status"], out["item_id"]) == ("matched", ITEM)
    assert out["matched_by"] == ("sku" if site == "depop" else "listing")
    # the usual sale: every OTHER site comes down, the one it sold on never
    assert sorted(t["marketplace"] for t in tasks(db, out["sale_id"])) == sorted(set(CORE) - {site})
    assert texts(sent, "group")[0].startswith(f"💰 Sold on {site.capitalize()}: {TITLE}")


def test_a_relisted_listings_sku_is_its_items(db, live):
    listed(db)
    assert match.base_sku(f"{ITEM}-r12") == ITEM and match.base_sku("HER-OWN-SKU-r") == "HER-OWN-SKU-r"
    assert match.item_for_sku(db, f"{ITEM}-r2") == ITEM and match.item_for_sku(db, ITEM) == ITEM
    assert match.item_for_sku(db, "i_999999_ffffff-r1") is None and match.item_for_sku(db, "-r1") is None
    # an order the sweep read with that SKU and nothing else (no listing, no title): the item's sale by it
    status, body, _ = call(db, "POST", "/orders", {"marketplace": "depop", "swept_at": iso(T), "orders": [
        {"order_id": "480012345678", "status": "to_ship", "status_text": "AWAITING_SHIPPING", "price": 50,
         "sold_at": iso(T - MINUTE), "sku": f"{ITEM}-r1"}]}, now=T)
    assert status == 200 and body["results"][0]["action"].startswith("recorded")
    assert db.one("SELECT item_id FROM sales WHERE order_id = '480012345678'")["item_id"] == ITEM


@pytest.mark.parametrize("site", ["poshmark", "vinted"])
def test_a_late_sale_email_naming_the_old_listing_finds_the_item_while_its_row_waits(db, live, sent, site):
    """The old listing sold seconds before the Mac deleted it; its email comes minutes later, the row queued with no
    address: the item is found by the address the row held, the other sites come down, and `sold` stops the relist."""
    listed(db)
    gone(db, site, T)
    mail = (posh_sale("m-late", url=URLS["poshmark"], date=stamp(T - MINUTE)) if site == "poshmark"
            else vinted_sale("m-late", url=URLS["vinted"], ship_by="Dec 2", date=stamp(T - MINUTE)))
    out = core.process_email(db, mail, T + 3 * MINUTE)
    assert (out["status"], out["item_id"], out["matched_by"]) == ("matched", ITEM, "listing")
    assert sorted(t["marketplace"] for t in tasks(db, out["sale_id"])) == sorted(set(CORE) - {site})
    body = mac_tasks(db, T + 4 * MINUTE)
    assert body["sold"] == [ITEM]                                  # the Mac skips the queued row: never posted again
    assert not [t for t in texts(sent, "ops") if "not one of the agent's listings" in t]


def test_without_the_old_address_that_sale_would_have_been_nobodys(db, live, sent):
    """The proof the test above bites: a mirror that forgot the old listing (as before WO71) finds no item for the
    same email — neither by its address nor by its title (a queued row was no candidate)."""
    listed(db)
    gone(db, "vinted", T)
    db.execute("UPDATE listings SET former = NULL")
    out = core.process_email(db, vinted_sale("m-late", url=URLS["vinted"], ship_by="Dec 2", date=stamp(T - MINUTE)),
                             T + 3 * MINUTE)
    assert out["status"] == "unmatched" and tasks(db) == []
    assert "not one of the agent's listings" in texts(sent, "ops")[-1]


def test_a_late_sale_email_with_only_a_title_finds_the_item_while_its_row_waits(db, live, sent):
    listed(db)
    core.sync(db, {"items": [{"id": "i_261120_bbbbbb", "title": "Zara Linen Blazer White size S", "price": 40,
                              "status": "ready", "priced": True, "updated_at": iso(T)}],
                   "listings": [{"item_id": "i_261120_bbbbbb", "marketplace": "poshmark", "status": "queued",
                                 "updated_at": iso(T)}]}, T)                      # never live: no title makes it a sale
    gone(db, "poshmark", T)
    out = core.process_email(db, posh_sale("m-late", url=None, order="6702bb11cc22dd33ee44ff55",
                                           date=stamp(T - MINUTE)), T + 3 * MINUTE)
    assert (out["status"], out["item_id"], out["matched_by"]) == ("matched", ITEM, "title")
    nobody = core.process_email(db, posh_sale("m-other", title="Zara Linen Blazer White size S", url=None,
                                              order="6702bb11cc22dd33ee44ff66", date=stamp(T)), T + 4 * MINUTE)
    assert nobody["status"] == "unmatched"                         # a row that was never live is no candidate, as before


@pytest.mark.parametrize("site", ["poshmark", "vinted"])
def test_a_late_sale_of_the_old_listing_takes_the_new_one_down_too(db, live, sent, site):
    """The new listing is already up when the old one's sale arrives: sold on that site, yet live there again — the
    new listing comes down with the other sites', by the Mac's usual take-down (its address in the task)."""
    listed(db)
    gone(db, site, T)
    up_again(db, site, T + MINUTE)
    mail = (posh_sale("m-late", url=URLS["poshmark"], date=stamp(T - MINUTE)) if site == "poshmark"
            else vinted_sale("m-late", url=URLS["vinted"], ship_by="Dec 2", date=stamp(T - MINUTE)))
    out = core.process_email(db, mail, T + 3 * MINUTE)
    assert (out["item_id"], out["matched_by"], out["sale_status"]) == (ITEM, "listing", "delisting")
    made = {t["marketplace"]: t["listing_url"] for t in tasks(db, out["sale_id"])}
    assert made == {**{s: URLS[s] for s in CORE if s != site}, site: URLS_B[site]}
    handed = {t["marketplace"]: (t["listing_url"], t["listing_id"]) for t in mac_tasks(db, T + 4 * MINUTE)["tasks"]}
    assert handed[site] == (URLS_B[site], IDS_B[site])
    # a second look (the order sweep, the next sync) makes none twice
    core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": site, "status": "posted", "photos_live": 4,
                                 "updated_at": iso(T + 5 * MINUTE)}]}, T + 5 * MINUTE)
    assert len(tasks(db, out["sale_id"])) == 3
    # still up there two hours later: the group's late line names it with the others
    [late] = core.late_takedowns(db, T + 3 * HOUR)
    assert late["sites"] == list(CORE)
    for task in tasks(db, out["sale_id"]):
        core.task_result(db, task["id"], "done", now=T + 3 * HOUR)
    assert texts(sent, "group")[-1] == f"✓ {TITLE} taken down on Poshmark, Depop and Vinted."
    assert listing(db, site)["status"] == "delisted" and core.late_takedowns(db, T + 4 * HOUR) == []


def test_the_listing_that_sold_is_never_taken_down_and_an_unknown_one_is_never_a_guess(db, live, sent):
    listed(db)
    gone(db, "vinted", T)
    up_again(db, "vinted", T + MINUTE)
    new = core.process_email(db, vinted_sale("m-new", url=URLS_B["vinted"], ship_by="Dec 2", date=stamp(T + HOUR)),
                             T + HOUR)
    assert sorted(t["marketplace"] for t in tasks(db, new["sale_id"])) == ["depop", "poshmark"]   # the usual sale
    listed(db, item="i_261101_cccccc", title="Frame Le High Straight Jeans size 27")
    gone(db, "vinted", T, item="i_261101_cccccc")
    up_again(db, "vinted", T + MINUTE, item="i_261101_cccccc", url="https://www.vinted.com/items/7088888888-frame",
             listing_id="7088888888")
    # a listing id our records never held (her own second listing of it), the item found by its title
    mail = vinted_sale("m-x", title="Frame Le High Straight Jeans size 27",
                       url="https://www.vinted.com/items/7011111111-frame", ship_by="Dec 2", date=stamp(T + HOUR))
    mail["text"] = mail["text"].replace("9876543210", "9876500002")                   # another order
    other = core.process_email(db, mail, T + HOUR)
    assert (other["item_id"], other["matched_by"]) == ("i_261101_cccccc", "title")
    assert sorted(t["marketplace"] for t in tasks(db, other["sale_id"])) == ["depop", "poshmark"]


def test_an_old_sale_and_a_listing_put_up_again_days_later_are_left_alone(db, live, sent):
    """It sold on Vinted (listing A) and five days later the row holds a new listing — put up again by her, nobody
    told the agent why. That is not a listing that sold seconds before its relist (replaced within a day of its sale):
    the new one is never taken down for the old sale."""
    listed(db)
    out = core.process_email(db, vinted_sale("m-1", ship_by="Dec 2", date=stamp(T)), T + MINUTE)
    for task in tasks(db, out["sale_id"]):
        core.task_result(db, task["id"], "done", now=T + 5 * MINUTE)
    gone(db, "vinted", T + 5 * DAY)
    up_again(db, "vinted", T + 5 * DAY + MINUTE)
    assert [(t["marketplace"], t["status"]) for t in tasks(db)] == [("poshmark", "done"), ("depop", "done")]
    assert listing(db, "vinted")["status"] == "posted"


def test_a_listing_live_now_wins_over_an_old_one_of_the_same_name(db, live):
    """Depop names a listing by its shop and title: a deleted listing's name can come back on another item."""
    listed(db)
    gone(db, "depop", T)
    assert match.item_for_listing(db, "depop", DEPOP_ID) == ITEM                     # only the old one holds it
    core.sync(db, {"items": [{"id": "i_261120_dddddd", "title": TITLE, "updated_at": iso(T)}],
                   "listings": [{"item_id": "i_261120_dddddd", "marketplace": "depop", "status": "posted",
                                 "url": URLS["depop"], "listing_id": DEPOP_ID, "updated_at": iso(T)}]}, T)
    assert match.item_for_listing(db, "depop", listing_url=URLS["depop"]) == "i_261120_dddddd"
    assert match.item_for_listing(db, "depop", "no-such-listing") is None


def test_an_order_naming_the_old_listing_is_the_items_sale(db, live, sent):
    """The sweep reads Poshmark's sold order of the OLD listing after the new one is up (no email came first)."""
    listed(db)
    gone(db, "poshmark", T)
    up_again(db, "poshmark", T + MINUTE)
    status, body, _ = call(db, "POST", "/orders", {"marketplace": "poshmark", "swept_at": iso(T + HOUR), "orders": [
        {"order_id": "6702bb11cc22dd33ee44ff55", "status": "to_ship", "status_text": "Sold",
         "title": "Lacoste", "price": 45, "sold_at": iso(T - MINUTE), "listing_id": POSH_ID}]}, now=T + HOUR)
    assert status == 200 and body["results"][0]["action"].startswith("recorded")
    sale = db.one("SELECT * FROM sales")
    assert (sale["item_id"], sale["listing_id"], sale["status"]) == (ITEM, POSH_ID, "delisting")
    assert {t["marketplace"]: t["listing_url"] for t in tasks(db, sale["id"])} == {
        "poshmark": URLS_B["poshmark"], "depop": URLS["depop"], "vinted": URLS["vinted"]}


def test_an_email_that_names_no_listing_waits_for_the_order_to_say_which_one_sold(db, live, sent):
    """Poshmark's email gives the title only: the item is found, but which of its two listings sold is not known —
    never a guess. The order the sweep reads names the old one: the new listing comes down then."""
    listed(db)
    gone(db, "poshmark", T)
    up_again(db, "poshmark", T + MINUTE)
    out = core.process_email(db, posh_sale("m-late", url=None, date=stamp(T - MINUTE)), T + 3 * MINUTE)
    assert (out["item_id"], out["matched_by"]) == (ITEM, "title")
    assert sorted(t["marketplace"] for t in tasks(db, out["sale_id"])) == ["depop", "vinted"]
    status, body, _ = call(db, "POST", "/orders", {"marketplace": "poshmark", "swept_at": iso(T + HOUR), "orders": [
        {"order_id": "6702bb11cc22dd33ee44ff55", "status": "to_ship", "status_text": "Sold", "title": TITLE,
         "price": 35, "sold_at": iso(T - MINUTE), "listing_id": POSH_ID}]}, now=T + HOUR)
    assert status == 200 and body["results"][0]["action"] == "linked, take-downs: poshmark"
    assert db.one("SELECT listing_id FROM sales WHERE id = ?", (out["sale_id"],))["listing_id"] == POSH_ID
    assert {t["marketplace"]: t["listing_url"] for t in tasks(db, out["sale_id"])}["poshmark"] == URLS_B["poshmark"]
    # an id the row never held (Depop's receipts give its own product number) is never kept as the sale's listing
    assert orders.note_listing(db, "depop", {"listing_id": "480011223344"}, {"id": "s_x", "item_id": ITEM}) is False
    assert orders.note_listing(db, "depop", {"listing_id": DEPOP_ID}, {"id": "s_x", "item_id": None}) is False


def test_ebays_order_for_the_old_listing_ends_the_new_one_from_azure(shop, db, sent):
    """eBay's order names the old item id (its SKU is the item's): the sale is the item's, and the new eBay listing —
    live again under another id — is ended by thrift-api itself, like any eBay take-down."""
    gone(db, "ebay", T)
    up_again(db, "ebay", T + MINUTE)
    shop.listing(LISTING, state="ENDED", sold=1)
    shop.listing(IDS_B["ebay"])
    shop.orders = [order(order_id="12-34567-89012", listing=LISTING, price="45.0", created=stamp(T - MINUTE),
                         ship_by="2026-12-02T07:59:59.000Z")]
    ebay.tick(db, T + 5 * MINUTE)
    sale = db.one("SELECT * FROM sales")
    assert (sale["item_id"], sale["listing_id"], sale["marketplace"]) == (ITEM, LISTING, "ebay")
    assert shop.ended == [IDS_B["ebay"]]                                              # the new one; never twice
    assert listing(db, "ebay")["status"] == "delisted"
    assert sorted(t["marketplace"] for t in tasks(db, sale["id"])) == sorted(SITES4)
    ebay.tick(db, T + 10 * MINUTE)
    assert shop.ended == [IDS_B["ebay"]] and len(db.query("SELECT id FROM sales")) == 1


def test_a_sale_while_a_row_waits_for_its_relist_stops_it(db, live, sent):
    listed(db)
    gone(db, "depop", T)
    out = core.process_email(db, posh_sale("m-1", date=stamp(T + MINUTE)), T + 2 * MINUTE)
    body = mac_tasks(db, T + 3 * MINUTE)
    assert body["sold"] == [ITEM]                                  # the Mac's queued Depop row becomes "skipped: sold"
    assert body["sold_on"] == [{"item": ITEM, "site": "poshmark"}]
    assert [t["marketplace"] for t in body["tasks"]] == ["vinted"]                    # only where it is live
    [late] = core.late_takedowns(db, T + 3 * HOUR)                 # … and only that one could ever be "still listed"
    assert late["sites"] == ["vinted"]
    # the Mac was a moment faster and the new Depop listing is up: it comes down like any listing synced after a sale
    up_again(db, "depop", T + 4 * MINUTE)
    [task] = mac_tasks(db, T + 5 * MINUTE)["tasks"]
    assert (task["marketplace"], task["listing_url"], task["sale_id"]) == ("depop", URLS_B["depop"], out["sale_id"])


def test_an_item_back_with_her_and_relisted_is_no_longer_held_as_sold(db, live, sent):
    """A return she relists ("back <words>"): its listings go up again — the queued rows are the relist itself, and
    the row of the site it sold on is live again. Its old sale must not skip the one or mark the other sold."""
    listed(db)
    out = core.process_email(db, posh_sale("m-1", date=stamp(T)), T + MINUTE)
    assert mac_tasks(db, T + 2 * MINUTE)["sold"] == [ITEM]
    db.execute("UPDATE sales SET shipped_at = ?, delivered_at = ?, status = 'done' WHERE id = ?",
               (iso(T + DAY), iso(T + 3 * DAY), out["sale_id"]))
    assert mac_tasks(db, T + 4 * DAY)["sold"] == [ITEM]            # delivered: still sold
    got = call(db, "POST", "/mac-event", {"kind": "back", "words": "lacoste tee"}, now=T + 6 * DAY)[1]
    assert got["status"] == "relisting"
    body = mac_tasks(db, T + 6 * DAY + MINUTE)
    assert (body["sold"], body["sold_on"]) == ([], []) and [r["sale_id"] for r in body["relist"]] == [out["sale_id"]]
    call(db, "POST", "/mac-event", {"kind": "relisted", "sale_id": out["sale_id"]}, now=T + 6 * DAY + HOUR)
    body = mac_tasks(db, T + 6 * DAY + 2 * HOUR)
    assert (body["sold"], body["sold_on"]) == ([], []) and "relist" not in body


def test_a_returned_items_new_listing_is_never_taken_down_for_its_old_sale(db, live, sent):
    """It sold on Depop (listing A), came back, and the Mac posts it on Depop again as a new listing (the old one is
    sold): that listing — posted in place of the one the sale names — is the relist, not a second listing to end."""
    listed(db)
    out = core.process_email(db, depop_sale("m-1", date=stamp(T)), T + MINUTE)               # names A's address
    for task in tasks(db, out["sale_id"]):
        core.task_result(db, task["id"], "done", now=T + 5 * MINUTE)
    db.execute("UPDATE sales SET shipped_at = ?, delivered_at = ?, status = 'done' WHERE id = ?",
               (iso(T + DAY), iso(T + 3 * DAY), out["sale_id"]))
    back = T + 6 * DAY
    assert call(db, "POST", "/mac-event", {"kind": "back", "words": "lacoste tee"}, now=back)[1]["status"] == "relisting"
    gone(db, "depop", back + MINUTE)                                                          # the Mac's relist
    up_again(db, "depop", back + 5 * MINUTE)
    for site in ("poshmark", "vinted"):
        core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": site, "status": "posted",
                                     "updated_at": iso(back + 5 * MINUTE)}]}, back + 5 * MINUTE)
    assert [t["status"] for t in tasks(db)] == ["done", "done"] and mac_tasks(db, back + HOUR)["tasks"] == []
    assert core.late_takedowns(db, back + DAY) == []
    assert [listing(db, site)["status"] for site in CORE] == ["posted", "posted", "posted"]


# --- the nets ---------------------------------------------------------------------------------------------------------

def test_no_net_calls_an_item_being_relisted_missing_or_failed(db, live, sent):
    """Every site's row queued at once, with no address: the timers say nothing and ask for no repost."""
    listed(db)
    for site in CORE:
        gone(db, site, T)
    core.sync(db, {"items": [{"id": ITEM, "status": "ready", "all_live_at": None, "updated_at": iso(T)}]}, T)
    for minutes in (5, 20, 65, 125, 185):
        at = T + minutes * MINUTE
        mac_beat(db, at)
        timers.every_5_min(db, at)
        timers.every_15_min(db, at)
    assert sent == [] and tasks(db) == []
    page = dashboard.render(core.dashboard_data(db, T + HOUR), T + HOUR)
    assert page.count('aria-label="queued"') == 3 and 'aria-label="failed"' not in page


def test_a_row_of_the_relist_cycle_is_never_reposted_by_the_safety_net(db, live, sent):
    listed(db, priced_at=T - 3 * HOUR)
    for site, error in (("depop", "relisting: cycle 1 — the new listing failed once, tried again"), ("vinted", "boom")):
        core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": site, "status": "failed", "url": None,
                                     "listing_id": None, "error": error, "updated_at": iso(T - 2 * HOUR)}]}, T)
    assert watch.unposted(db, T, "live") == {"asked": [f"{ITEM}|vinted"], "said": []}          # Vinted's only
    assert [t["marketplace"] for t in tasks(db)] == ["vinted"]
    for at in (T + 2 * HOUR, T + 5 * HOUR):
        watch.unposted(db, at, "live")
    assert not [t for t in texts(sent) if "isn't on Depop" in t]


def test_the_two_hour_net_leaves_a_site_being_relisted_and_names_one_that_then_fails(db, live, sent):
    listed(db, priced_at=T - 3 * HOUR)
    gone(db, "depop", T - HOUR)
    assert watch.not_live(db, T, "live") == [] and sent == []
    core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": "depop", "status": "failed",
                                 "error": "Mismatch: size-input S", "updated_at": iso(T + MINUTE)}]}, T + MINUTE)
    assert watch.not_live(db, T + 2 * MINUTE, "live") == [ITEM]
    assert texts(sent) == [f"🚨 {TITLE} isn't live everywhere 2 h after its price — Depop: Mismatch: size-input S"]


def test_a_price_with_every_site_being_relisted_is_no_stall(db, live, sent):
    listed(db, priced_at=T - HOUR)
    for site in CORE:
        gone(db, site, T - 50 * MINUTE)
    mac_beat(db, T)
    assert stalls.priced_unposted(db, T, "live") == []
    listed(db, item="i_261127_eeeeee", title="Zara Moto Jacket", priced_at=T - HOUR, sites=())
    core.sync(db, {"listings": [{"item_id": "i_261127_eeeeee", "marketplace": site, "status": "queued",
                                 "updated_at": iso(T - HOUR)} for site in CORE]}, T)
    assert stalls.priced_unposted(db, T, "live") == ["i_261127_eeeeee"]               # a new item waiting: still told


# --- the dashboard and the shipping list ------------------------------------------------------------------------------

def test_the_dashboard_follows_the_new_listing(db, live):
    """After the relist: live since the new listing, her own price — never the old listing's drop or its price."""
    listed(db)
    cut = LISTED + 14 * DAY
    core.sync(db, {"items": [{"id": ITEM, "drop_stage": 1, "next_drop_at": None, "updated_at": iso(cut)}],
                   "listings": [{"item_id": ITEM, "marketplace": site, "price_live": 45, "price_read_at": iso(cut + HOUR),
                                 "updated_at": iso(cut + HOUR)} for site in CORE],
                   "price_changes": [{"id": f"pc_{site}", "item_id": ITEM, "marketplace": site, "stage": "auto_1",
                                      "old_price": 50, "new_price": 45, "pct": 10, "status": "done",
                                      "done_at": iso(cut), "created_at": iso(cut), "updated_at": iso(cut)}
                                     for site in CORE]}, cut + HOUR)
    [item] = core.dashboard_data(db, T)["items"]
    assert len(item["drops"]["done"]) == 3 and item["drops"]["price_now"] == 45
    assert "drop Tue Nov 10 $50 → $45" in dashboard.render(core.dashboard_data(db, T), T)
    for site in CORE:                                              # day 30: deleted everywhere, posted again
        gone(db, site, T)
        up_again(db, site, T + 5 * MINUTE)                         # the Mac's row still carries the old price read
    core.sync(db, {"items": [{"id": ITEM, "all_live_at": iso(T + 5 * MINUTE), "drop_stage": 0,
                              "next_drop_at": iso(T + 5 * MINUTE + 14 * DAY), "updated_at": iso(T + 5 * MINUTE)}]},
              T + 5 * MINUTE)
    [item] = core.dashboard_data(db, T + HOUR)["items"]
    assert item["drops"]["done"] == [] and item["drops"]["price_now"] is None
    assert (item["drops"]["live_since"], item["drops"]["stage"]) == (iso(T + 5 * MINUTE), 0)
    assert {site: row["url"] for site, row in item["listings"].items()} == {site: URLS_B[site] for site in CORE}
    page = dashboard.render(core.dashboard_data(db, T + HOUR), T + HOUR)
    assert "live since Fri Nov 27 · 0 days · next drop Fri Dec 11" in page and "$45" not in page and "$50" in page
    # the new listing's own price, once the Mac reads it — and its own cut on day 14
    core.sync(db, {"listings": [{"item_id": ITEM, "marketplace": "depop", "price_live": 50,
                                 "price_read_at": iso(T + 20 * MINUTE), "updated_at": iso(T + 20 * MINUTE)}],
                   "price_changes": [{"id": "pc_depop_2", "item_id": ITEM, "marketplace": "depop", "stage": "auto_1",
                                      "old_price": 50, "new_price": 45, "pct": 10, "status": "done",
                                      "done_at": iso(T + 14 * DAY), "updated_at": iso(T + 14 * DAY)}]}, T + 14 * DAY)
    [item] = core.dashboard_data(db, T + 15 * DAY)["items"]
    assert item["drops"]["price_now"] == 50 and [d["done_at"] for d in item["drops"]["done"]] == [iso(T + 14 * DAY)]


def test_the_days_count_leaves_out_a_listing_posted_in_place_of_an_earlier_one(db, live):
    listed(db)
    for site in CORE:
        gone(db, site, T)
        up_again(db, site, T + 5 * MINUTE)
    assert stalls.today_line(db, "2026-11-27", NINE) == ("Today: 0 shared · 0 priced · 0 posted on Poshmark, 0 Depop, "
                                                         "0 Vinted · 0 waiting")
    # an item of today whose listing was replaced the same day (a Vinted repost for its brand) is still today's post
    listed(db, item="i_261127_ffffff", title="Mango Blazer", priced_at=T, at=T + HOUR, sites=("vinted",))
    gone(db, "vinted", T + 2 * HOUR, item="i_261127_ffffff")
    core.sync(db, {"listings": [{"item_id": "i_261127_ffffff", "marketplace": "vinted", "status": "posted",
                                 "url": "https://www.vinted.com/items/7077777777-mango", "listing_id": "7077777777",
                                 "posted_at": iso(T + HOUR), "updated_at": iso(T + 3 * HOUR)}]}, T + 3 * HOUR)
    assert stalls.today_line(db, "2026-11-27", NINE) == ("Today: 0 shared · 1 priced · 0 posted on Poshmark, 0 Depop, "
                                                         "1 Vinted · 0 waiting")


def test_the_shipping_list_links_the_listing_that_sold(db, live, sent):
    listed(db)
    gone(db, "poshmark", T)
    up_again(db, "poshmark", T + MINUTE)
    core.process_email(db, posh_sale("m-late", url=URLS["poshmark"], date=stamp(T - MINUTE)), T + 3 * MINUTE)
    [(sale, _)] = shiplist.open_sales(db, T + HOUR)[0]
    assert sale.url == URLS["poshmark"]                            # the old listing's page: the one her buyer bought
    # a relisted item whose NEW listing sold (the email names none): the row's own address, as always
    listed(db, item="i_261101_cccccc", title="Frame Le High Straight Jeans size 27", sites=("vinted",))
    gone(db, "vinted", T, item="i_261101_cccccc")
    up_again(db, "vinted", T + MINUTE, item="i_261101_cccccc", url="https://www.vinted.com/items/7088888888-frame",
             listing_id="7088888888")
    core.process_email(db, vinted_sale("m-2", title="Frame Le High Straight Jeans size 27", url=None, ship_by="Dec 2",
                                       date=stamp(T)), T + 4 * MINUTE)
    assert {s.site: s.url for s, _ in shiplist.open_sales(db, T + HOUR)[0]} == {
        "poshmark": URLS["poshmark"], "vinted": "https://www.vinted.com/items/7088888888-frame"}
