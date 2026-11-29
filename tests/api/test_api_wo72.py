"""WO72 — every open sale's status from its site two ways (the owner, Sun Nov 29: "agent needs to see each platform sold
orders and open chats to see if it was shipped"; live: Vinted's sold orders answered 404 from Sun Nov 22, the job watch
said so once on Nov 23 and never again, and for a week no Vinted sale was seen shipped, delivered or cancelled):

1. POST /orders — a body "per_sale": true is the Mac's reads of each sale's own page (Vinted's transaction or chat,
   Depop's sold item, Poshmark's order page); an entry's "via", "read_at" and "sale_id" (that sale, never a guess,
   never a new one; no order id needed); `sale_reads:<site>` kept, `orders:<site>` left alone; every read tied to a
   sale is its last status read (status_seen, status_read_at, status_via) — a sweep's too.
2. GET /sales?state=unsettled — the sales the Mac keeps an eye on, with their last read, listing and order row.
3. the watchdog — a site's sold orders unread 12 h (or 2 reads failed): ONE private line a New York day while it lasts.
4. eBay's second way — an open eBay sale the 5-minute read didn't settle, read by its own order (getOrder).
5. the 9 PM list — "⚠️ status not read since …" in a package nothing read today; how each site was checked; one "✓"
   line per sale a read took off the list today.
6. eBay's GetBestOffers "20140" (verified live on three of our listings): no Best Offer, so 0 open offers.

Sun 2026-11-29 is EST (UTC−5); the quiet hours are the owner's (8:30 AM – 2:00 PM) unless a test says otherwise."""
from __future__ import annotations

import html
import json
import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from apitools import IDS, NOW, URLS, call, seed, texts, utc
from ebayfake import BUYER_ID, EBAY_URL, LISTING, PRIVATE, beat, connect, everything, order, unpaid_order

from thrift_api import core, ebay, orders, relistcheck, shiplist, stalls, timers
from thrift_api.util import iso

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
SUN, MON, TUE = date(2026, 11, 29), date(2026, 11, 30), date(2026, 12, 1)
THU, SAT, NOV22 = date(2026, 11, 26), date(2026, 11, 28), date(2026, 11, 22)
MINUTE, HOUR = timedelta(minutes=1), timedelta(hours=1)
MAC_QUIET = {"enabled": True, "start": "08:30", "end": "14:00", "timezone": "America/New_York", "days": "all",
             "allow_takedowns": False, "override": None}
LOFT, ZARA = "6aee36bb1ae90084d3cffaa3", "6af1eec48e9e5e7662bfd94d"
POSH_URL = f"https://poshmark.com/listing/Zara-Kelly-Green-Satin-Blouse-{ZARA}"
SITES4 = ("poshmark", "depop", "vinted", "ebay")
OID = "12-34567-89012"                                   # ebayfake.order()'s


def ny(h: int, m: int = 0, day: date = SUN) -> datetime:
    return datetime.combine(day, time(h, m), tzinfo=NY).astimezone(UTC)


NINE_PM = ny(21, 0)


@pytest.fixture
def live(db, monkeypatch):
    monkeypatch.setenv("SALES_MODE", "live")
    core.put_setting(db, "go_live_at", "2026-10-01T00:00:00+00:00")


def item(db, iid: str, title: str, mp: str | None = None, url: str | None = None) -> None:
    db.execute("INSERT INTO items (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
               (iid, title, "2026-11-01T12:00:00+00:00", "2026-11-01T12:00:00+00:00"))
    if mp:
        db.execute("INSERT INTO listings (item_id, marketplace, status, url, updated_at) VALUES (?, ?, 'sold', ?, ?)",
                   (iid, mp, url, "2026-11-01T12:00:00+00:00"))


def sale(db, sid: str, mp: str, title: str, sold: datetime, *, item_id: str | None = None, order_id: str | None = None,
         status: str = "matched", ship_by: str = "2026-12-01", shipped_at: str | None = None,
         listing_id: str | None = None, message_id: str | None = None, payment: str | None = None) -> None:
    db.execute("INSERT INTO sales (id, marketplace, item_id, listing_id, title_seen, price, order_id, sold_at, ship_by, "
               "ship_by_source, shipped_at, status, message_id, payment, created_at) VALUES (?, ?, ?, ?, ?, 40, ?, ?, ?, "
               "'rule', ?, ?, ?, ?, ?)", (sid, mp, item_id, listing_id, title, order_id, iso(sold), ship_by, shipped_at,
                                          status, message_id, payment, iso(sold)))


def report(db, mp: str, *entries: dict, at: datetime, per_sale: bool = False) -> list[dict]:
    body = {"marketplace": mp, "swept_at": iso(at), "orders": list(entries), **({"per_sale": True} if per_sale else {})}
    status, got, _ = call(db, "POST", "/orders", body, now=at)
    assert status == 200, got
    return got["results"]


def row(db, sid: str) -> dict:
    return db.one("SELECT * FROM sales WHERE id = ?", (sid,))


def read_of(db, sid: str) -> tuple:
    r = row(db, sid)
    return r["status_seen"], r["status_read_at"], r["status_via"]


def heartbeats(db) -> dict:
    return {r["source"]: r for r in db.query("SELECT * FROM heartbeats")}


def plain(text: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def the_list(db, sent, now: datetime = NINE_PM) -> str:
    """Tonight's list as the group reads it (every message of it, tags gone)."""
    before = len(sent)
    timers.night_list(db, now, "live")
    return "\n".join(plain(t) for chat, t, _ in sent[before:] if chat == "group")


def block_of(text: str, title: str) -> str:
    """The package whose first line names `title`."""
    return next(b for b in text.split("\n\n") if re.search(rf"^\d+\. {re.escape(title)}", b, re.M))


# --- 1. POST /orders: the reads of each sale's own page ------------------------------------------------------------

def test_a_read_of_a_sales_own_page_is_that_sale_by_its_id_with_no_order_id(db, live, sent):
    item(db, "i_birk", "Birkenstock Rio Kids Sandals Silver, Toddler size 8")
    sale(db, "s_birk", "vinted", "Birkenstock Rio Kids Sandals", ny(10, 0, THU), item_id="i_birk")
    core.heartbeat(db, "orders:vinted", {"orders": 4}, ny(14, 0, NOV22))       # the last sold-orders read that came
    [got] = report(db, "vinted", {"sale_id": "s_birk", "status": "shipped", "status_text": "Shipped", "via": "transaction",
                                  "read_at": iso(ny(18, 10)), "shipped_at": iso(ny(17, 2))}, at=ny(18, 12), per_sale=True)
    assert got == {"order_id": None, "status": "shipped", "sale_id": "s_birk", "action": "linked, shipped"}
    r = row(db, "s_birk")
    assert r["shipped_at"] == iso(ny(17, 2)) and r["order_id"] is None                 # no order id made up
    assert read_of(db, "s_birk") == ("shipped", iso(ny(18, 10)), "transaction")
    [kept] = db.query("SELECT * FROM orders")
    assert (kept["order_id"], kept["sale_id"], kept["status"]) == ("#s_birk", "s_birk", "shipped")   # its own row
    beats = heartbeats(db)
    assert beats["orders:vinted"]["last_seen"] == iso(ny(14, 0, NOV22))               # the sold list: not read
    assert json.loads(beats["sale_reads:vinted"]["info"]) == {"sales": 1, "at": iso(ny(18, 12))}
    assert sent == []                                                                  # shipped: quiet


def test_a_read_of_one_sale_never_guesses_and_never_records_a_new_sale(db, live, sent):
    sale(db, "s_book", "vinted", "Book about basketball", ny(13, 1, SAT))
    sale(db, "s_depop", "depop", "Frame Jeans", ny(13, 1, SAT))
    got = report(db, "vinted",
                 {"sale_id": "s_nobody", "status": "shipped"},                         # no such sale
                 {"sale_id": "s_depop", "status": "shipped"},                          # Depop's, not Vinted's
                 {"sale_id": "s_book", "order_id": "24141255168", "status": "lost"},    # no status we know
                 {"order_id": "24999999999", "status": "to_ship", "title": "Something nobody sold",
                  "sold_at": iso(ny(10, 0))},                                          # nothing to tie it to
                 {"order_id": "24141255168", "status": "shipped", "title": "Book about basketball",
                  "sold_at": iso(ny(13, 1, SAT))},                                    # no sale id: the sweep's rules
                 at=ny(18, 0), per_sale=True)
    assert [r["action"] for r in got] == ["skipped: unknown sale", "skipped: unknown sale",
                                          "skipped: no order id or no known status", "skipped: no sale to tie it to",
                                          "linked, shipped"]
    assert got[4]["sale_id"] == "s_book" and row(db, "s_depop")["shipped_at"] is None
    assert db.one("SELECT COUNT(*) AS n FROM sales")["n"] == 2 and sent == []         # never a new sale, no 💰
    assert db.one("SELECT 1 AS x FROM orders WHERE order_id = '24999999999'") is None   # nothing kept of it
    assert json.loads(heartbeats(db)["sale_reads:vinted"]["info"])["sales"] == 1


def test_a_read_naming_both_ids_keys_the_order_row_by_its_id_and_ties_it_to_that_sale(db, live):
    sale(db, "s_zara", "poshmark", "Zara Kelly Green Satin Blouse", ny(12, 0, THU))
    [got] = report(db, "poshmark", {"order_id": ZARA, "sale_id": "s_zara", "status": "to_ship",
                                    "status_text": "Order Placed", "via": "order page"}, at=ny(16, 0), per_sale=True)
    assert (got["order_id"], got["sale_id"], got["action"]) == (ZARA, "s_zara", "linked")
    kept = db.one("SELECT * FROM orders WHERE order_id = ?", (ZARA,))
    assert (kept["sale_id"], kept["status"]) == ("s_zara", "to_ship") and row(db, "s_zara")["order_id"] == ZARA
    assert read_of(db, "s_zara") == ("to_ship", iso(ny(16, 0)), "order page")
    assert "orders:poshmark" not in heartbeats(db)


def test_a_read_naming_no_order_goes_in_the_row_the_sales_order_has(db, live):
    sale(db, "s_tide", "depop", "Southern Tide Stripe Crew Neck", ny(12, 6, SAT))
    report(db, "depop", {"order_id": "480013913120", "status": "to_ship", "status_text": "AWAITING_SHIPPING",
                         "sold_at": iso(ny(12, 6, SAT))}, at=ny(15, 0))               # the sweep tied it
    assert row(db, "s_tide")["order_id"] == "480013913120"
    report(db, "depop", {"sale_id": "s_tide", "status": "shipped", "via": "order page"}, at=ny(18, 0), per_sale=True)
    assert [(r["order_id"], r["status"]) for r in db.query("SELECT * FROM orders")] == [("480013913120", "shipped")]
    assert row(db, "s_tide")["shipped_at"] == iso(ny(18, 0))


def test_every_read_is_the_sales_last_status_read_a_sweeps_too_and_an_older_one_never_replaces_it(db, live):
    sale(db, "s_v", "vinted", "Unicorn head", ny(10, 0, SAT), order_id="23674345744")
    report(db, "vinted", {"order_id": "23674345744", "status": "to_ship", "status_text": "Payment successful!"},
           at=ny(15, 0))
    assert read_of(db, "s_v") == ("to_ship", iso(ny(15, 0)), "orders")               # a sweep's read
    report(db, "vinted", {"order_id": "23674345744", "status": "to_ship"}, at=ny(16, 0))
    assert read_of(db, "s_v") == ("to_ship", iso(ny(16, 0)), "orders")               # "still to ship" is a read too
    report(db, "vinted", {"sale_id": "s_v", "status": "awaiting_scan", "via": "chat", "read_at": iso(ny(15, 30))},
           at=ny(17, 0), per_sale=True)                                                # read before the last one
    assert read_of(db, "s_v") == ("to_ship", iso(ny(16, 0)), "orders")
    assert db.one("SELECT status, last_seen FROM orders") == {"status": "to_ship", "last_seen": iso(ny(16, 0))}
    report(db, "vinted", {"sale_id": "s_v", "status": "to_ship", "via": "telepathy", "read_at": iso(ny(23, 0))},
           at=ny(17, 5), per_sale=True)              # a word that isn't a way, a time not come yet: the sold list, now
    assert read_of(db, "s_v") == ("to_ship", iso(ny(17, 5)), "orders")
    report(db, "vinted", {"sale_id": "s_v", "status": "to_ship", "via": "api"}, at=ny(17, 10), per_sale=True)
    assert read_of(db, "s_v")[2] == "orders"                                          # "api" is eBay's, read here


# --- 2. GET /sales?state=unsettled -----------------------------------------------------------------------------------

def test_unsettled_is_every_sale_the_9_pm_list_holds_with_its_last_read_listing_and_order(db, live):
    item(db, "i_zara", "Zara Kelly Green Satin Blouse size S", "poshmark", POSH_URL)
    sale(db, "s_ship", "poshmark", "Zara Kelly Green Satin Blouse", ny(12, 0, THU), item_id="i_zara", order_id=ZARA)
    sale(db, "s_wait", "poshmark", "Loft Cropped Utility Jacket", ny(12, 0, THU), order_id=LOFT)
    report(db, "poshmark", {"order_id": ZARA, "status": "to_ship"}, {"order_id": LOFT, "status": "awaiting_scan"},
           at=ny(20, 31))
    sale(db, "s_unpaid", "ebay", "Edikted Crochet Mini Dress", ny(18, 37, THU), payment="unpaid")
    db.execute("INSERT INTO email_events (message_id, marketplace, kind, status, parsed_json, created_at) VALUES "
               "('m1', 'depop', 'SALE', 'matched', ?, ?)",
               (json.dumps({"listing_url": "https://www.depop.com/products/shop-jens-maxi-9f9f/"}), iso(ny(9, 0))))
    item(db, "i_jen", "Jen's Pirate Booty Maxi", "depop", "https://www.depop.com/products/shop-jens-maxi-relisted-77/")
    sale(db, "s_email", "depop", "Jen's Pirate Booty Maxi", ny(9, 0), item_id="i_jen", message_id="m1")
    sale(db, "s_id", "vinted", "Little blue truck", ny(9, 0), listing_id="10734492762")
    # not unsettled: shipped, closed, or a read of its site showing it gone
    sale(db, "s_shipped", "depop", "Shipped", ny(9, 0), shipped_at=iso(ny(11, 0)))
    for sid, status in (("s_done", "done"), ("s_cancel", "cancelled"), ("s_double", "double_sale"),
                        ("s_merged", "merged")):
        sale(db, sid, "vinted", sid, ny(9, 0), status=status)
    sale(db, "s_seen", "vinted", "Seen cancelled", ny(9, 0))
    db.execute("UPDATE sales SET status_seen = 'cancelled' WHERE id = 's_seen'")
    sale(db, "s_back", "depop", "Returned", ny(9, 0), order_id="4801")
    db.execute("INSERT INTO orders (marketplace, order_id, sale_id, status, last_seen, first_seen) VALUES "
               "('depop', '4801', 's_back', 'returned', ?, ?)", (iso(ny(20, 0)), iso(ny(20, 0))))
    status, body, _ = call(db, "GET", "/sales", query={"state": "unsettled"}, now=NINE_PM)
    assert status == 200
    got = {s["id"]: s for s in body["sales"]}
    assert set(got) == {"s_ship", "s_wait", "s_unpaid", "s_email", "s_id"}
    ship = got["s_ship"]
    assert {k: ship[k] for k in ("status_seen", "status_read_at", "status_via", "order_status", "order_seen_at",
                                 "listing_url", "order_id", "title", "tasks")} == {
        "status_seen": "to_ship", "status_read_at": iso(ny(20, 31)), "status_via": "orders", "order_status": "to_ship",
        "order_seen_at": iso(ny(20, 31)), "listing_url": POSH_URL, "order_id": ZARA,
        "title": "Zara Kelly Green Satin Blouse size S", "tasks": []}
    assert got["s_wait"]["order_status"] == "awaiting_scan"                            # the 📮 block's: still watched
    assert (got["s_unpaid"]["payment"], got["s_unpaid"]["status_seen"], got["s_unpaid"]["order_status"]) == (
        "unpaid", None, None)
    assert got["s_email"]["listing_url"] == "https://www.depop.com/products/shop-jens-maxi-9f9f/"   # its own first
    assert got["s_id"]["listing_url"] == "https://www.vinted.com/items/10734492762"
    assert {s["id"] for s in core.sales_list(db, "open")} >= {"s_seen", "s_back"}        # the old lists as they were
    status, body, _ = call(db, "GET", "/sales", query={"state": "settled"})
    assert status == 400 and body == {"error": "state is open, unmatched, unsettled or all"}


# --- 3. the watchdog: a site's sold orders unread --------------------------------------------------------------------

def mac(db, at: datetime, **reads) -> None:
    """The Mac's heartbeat at `at`: its quiet hours and its `orders_reads`."""
    core.heartbeat(db, "mac", {"quiet": MAC_QUIET, "orders_reads": reads}, at)


def broken(**kw) -> dict:
    """Vinted's reads as the Mac counts them since Nov 22: its last good one at 2:00 PM, failing every time since."""
    return {"ok_at": iso(ny(14, 0, NOV22)), "failed_at": iso(ny(14, 2)), "fails": 31, "since": iso(ny(20, 0, NOV22)),
            "warned_on": None, "sale_reads_at": None, **kw}


def test_vinted_unread_since_nov_22_is_one_line_a_day_while_it_lasts(db, live, sent):
    core.heartbeat(db, "orders:vinted", {"orders": 4}, ny(14, 0, NOV22))
    item(db, "i_birk", "Birkenstock Rio Kids Sandals")
    sale(db, "s_birk", "vinted", "Birkenstock Rio Kids Sandals", ny(10, 0, THU), item_id="i_birk")
    report(db, "vinted", {"sale_id": "s_birk", "status": "to_ship", "via": "transaction"}, at=ny(15, 10), per_sale=True)
    mac(db, ny(16, 0), vinted=broken())
    assert stalls.orders_unread(db, ny(16, 1), "live") == []                # seen first: the Mac's hour to say it
    mac(db, ny(16, 55), vinted=broken())
    assert stalls.orders_unread(db, ny(17, 0), "live") == []                # 59 minutes
    mac(db, ny(17, 0), vinted=broken())
    assert stalls.orders_unread(db, ny(17, 1), "live") == ["vinted"]
    assert sent == [("ops", "⚠️ Vinted's sold orders haven't been read since Sun Nov 22, 2:00 PM — each open sale is "
                            "read from its own page meanwhile (last 3:10 PM).", False)]
    for h in (18, 20, 23):
        mac(db, ny(h, 0), vinted=broken())
        assert stalls.orders_unread(db, ny(h, 1), "live") == []             # once a day
    mac(db, ny(15, 0, MON), vinted=broken())                                 # the next day: again
    assert stalls.orders_unread(db, ny(15, 1, MON), "live") == []
    mac(db, ny(16, 0, MON), vinted=broken())
    assert stalls.orders_unread(db, ny(16, 2, MON), "live") == ["vinted"]
    assert texts(sent)[-1] == ("⚠️ Vinted's sold orders haven't been read since Sun Nov 22, 2:00 PM — and no sale of "
                               "it was read any other way today.")
    assert len(sent) == 2 and timers.every_5_min(db, ny(16, 7, MON))["stalls"]["orders"] == []


def test_no_line_from_here_on_a_day_the_mac_said_its_own(db, live, sent):
    core.heartbeat(db, "orders:vinted", {}, ny(14, 0, NOV22))
    for at in (ny(16, 0), ny(17, 5), ny(19, 0)):
        mac(db, at, vinted=broken(warned_on="2026-11-29"))
        assert stalls.orders_unread(db, at + MINUTE, "live") == []
    assert sent == []


def test_it_rests_in_the_quiet_hours_and_needs_a_fresh_heartbeat(db, live, sent):
    core.heartbeat(db, "orders:vinted", {}, ny(14, 0, NOV22))
    mac(db, ny(8, 20), vinted=broken())
    for h, m in ((8, 31), (10, 0), (13, 59), (14, 20)):
        assert stalls.orders_unread(db, ny(h, m), "live") == [], (h, m)
    assert stalls.orders_unread(db, ny(14, 31), "live") == []                 # its heartbeat is six hours old
    mac(db, ny(14, 40), vinted=broken())
    assert stalls.orders_unread(db, ny(14, 41), "live") == []
    mac(db, ny(15, 40), vinted=broken())
    assert stalls.orders_unread(db, ny(15, 41), "live") == ["vinted"]
    assert texts(sent)[-1].startswith("⚠️ Vinted's sold orders haven't been read since Sun Nov 22, 2:00 PM — ")


@pytest.mark.parametrize("reads", [None, {}, {"vinted": "broken"}, {"poshmark": {"ok_at": "2026-11-29T21:00:00+00:00"}},
                                   "broken"])
def test_a_site_the_heartbeat_doesnt_name_is_never_an_alarm(db, live, sent, reads):
    core.heartbeat(db, "orders:vinted", {}, ny(14, 0, NOV22))                # stale — but the Mac doesn't say
    for at in (ny(16, 0), ny(17, 30)):
        core.heartbeat(db, "mac", {"quiet": MAC_QUIET, **({"orders_reads": reads} if reads is not None else {})}, at)
        assert stalls.orders_unread(db, at + MINUTE, "live") == []
    assert sent == []


@pytest.mark.parametrize("vinted", [{}, {"fails": "31"}, {"fails": True}, {"fails": 1}, {"ok_at": "soon", "fails": None}])
def test_reads_the_heartbeat_names_but_cant_date_or_count_are_never_an_alarm(db, live, sent, vinted):
    for at in (ny(16, 0), ny(17, 30)):                                       # no sold-orders read ever came either
        mac(db, at, vinted=vinted)
        assert stalls.orders_unread(db, at + MINUTE, "live") == []
    assert sent == []


def test_two_failed_reads_in_a_row_are_enough_and_a_good_read_ends_it(db, live, sent):
    core.heartbeat(db, "orders:poshmark", {}, ny(14, 5))
    posh = {"ok_at": iso(ny(14, 5)), "failed_at": iso(ny(20, 30)), "fails": 2, "since": iso(ny(20, 5)),
            "warned_on": None, "sale_reads_at": iso(ny(20, 35))}
    mac(db, ny(20, 40), poshmark={**posh, "fails": 1})
    assert stalls.orders_unread(db, ny(20, 41), "live") == []                # one failure: not yet
    mac(db, ny(20, 45), poshmark=posh)
    assert stalls.orders_unread(db, ny(20, 46), "live") == []
    mac(db, ny(21, 45), poshmark=posh)
    assert stalls.orders_unread(db, ny(21, 46), "live") == ["poshmark"]
    assert texts(sent) == ["⚠️ Poshmark's sold orders haven't been read since 2:05 PM — each open sale is read from "
                           "its own page meanwhile (last 8:35 PM)."]


def test_ebays_own_read_unread_12_hours_is_its_daily_line_said_at_once(db, live, fake_ebay, sent):
    assert connect(db, now=ny(9, 0, SAT))[0] == 200
    core.put_setting(db, ebay.ORDERS_READ, iso(ny(15, 0, SAT)))
    core.put_setting(db, ebay.ORDERS_ERROR, json.dumps({"since": iso(ny(15, 5, SAT)), "at": iso(ny(15, 55)),
                                                         "what": "HTTP 500", "said": iso(ny(16, 5, SAT))}))
    sent.clear()
    beat(db, ny(15, 55))                                                      # the Mac: eBay is on
    assert stalls.orders_unread(db, ny(16, 0), "live") == ["ebay"]
    assert texts(sent) == ["⚠️ eBay's sold orders haven't been read since Sat Nov 28, 3:00 PM — it has no open sale "
                           "meanwhile."]
    assert stalls.orders_unread(db, ny(17, 0), "live") == []                 # once a day
    sale(db, "s_e", "ebay", "Zara TRF Leather Moto Jacket", ny(12, 0, SAT), order_id="21-15038-17628")
    beat(db, ny(15, 55, MON))
    assert stalls.orders_unread(db, ny(16, 0, MON), "live") == ["ebay"]
    assert texts(sent)[-1] == ("⚠️ eBay's sold orders haven't been read since Sat Nov 28, 3:00 PM — and no sale of it "
                               "was read any other way today.")
    core.heartbeat(db, "sale_reads:ebay", {"sales": 1, "at": iso(ny(15, 10, TUE))}, ny(15, 10, TUE))
    beat(db, ny(15, 55, TUE))
    assert stalls.orders_unread(db, ny(16, 0, TUE), "live") == ["ebay"]
    assert texts(sent)[-1] == ("⚠️ eBay's sold orders haven't been read since Sat Nov 28, 3:00 PM — each open sale is "
                               "read by its own order meanwhile (last 3:10 PM).")
    core.put_setting(db, ebay.ORDERS_READ, iso(ny(16, 0, date(2026, 12, 2))))
    assert stalls.orders_unread(db, ny(17, 0, date(2026, 12, 2)), "live") == []   # read again: nothing to say


# --- 4. eBay's second way: an open sale's own order ------------------------------------------------------------------

@pytest.fixture
def shop(db, live, fake_ebay, sent):
    """eBay connected (apitools.NOW: Thu Oct 8, 11:00 AM EDT), the item listed on all four sites."""
    assert connect(db)[0] == 200
    seed(db, sites=SITES4, urls={**URLS, "ebay": EBAY_URL}, ids={**IDS, "ebay": LISTING})
    fake_ebay.listing()
    return fake_ebay


def recorded(shop, db, sent, **kw) -> dict:
    """An eBay sale of ours, as the 5-minute read records it at NOW — then eBay changes nothing it would bring."""
    shop.orders = [order(**kw)]
    assert ebay.read_orders(db, NOW)["recorded"] == 1
    shop.orders = []
    sent.clear()
    return db.one("SELECT * FROM sales WHERE marketplace = 'ebay'")


def test_an_open_ebay_sale_the_read_didnt_settle_is_read_by_its_own_order(shop, db, sent):
    s = recorded(shop, db, sent)
    assert (s["status_seen"], s["status_read_at"], s["status_via"]) == ("to_ship", iso(NOW), "api")
    assert ebay.read_open_sales(db, NOW + 5 * MINUTE) == {"read": 0}          # sold an hour ago, due Monday
    later = NOW + 25 * HOUR
    ebay.read_orders(db, later)                                              # nothing new on eBay, it says
    shop.order_pages[OID] = order(status="FULFILLED")                       # … but the order has shipped
    assert ebay.read_open_sales(db, later + MINUTE) == {"read": 1, "missing": 0, "tied": 1}
    s = db.one("SELECT * FROM sales WHERE marketplace = 'ebay'")
    assert s["shipped_at"] == iso(later + MINUTE) and (s["status_seen"], s["status_via"]) == ("shipped", "api")
    assert ("order", OID) in shop.calls
    beats = heartbeats(db)
    assert json.loads(beats["sale_reads:ebay"]["info"]) == {"sales": 1, "at": iso(later + MINUTE)}
    assert beats["orders:ebay"]["last_seen"] == iso(later)                    # the sold orders' read: its own
    assert texts(sent, "group") == []                                          # shipped: quiet
    text = everything(db)
    assert BUYER_ID not in text and not any(p in text for p in PRIVATE)       # ids and states only, never the buyer
    assert ebay.read_open_sales(db, later + 6 * MINUTE) == {"read": 0}        # settled: not read again
    assert timers.every_5_min(db, later + 11 * MINUTE)["ebay"]["sales"] == {"read": 0}


def test_a_ship_by_tomorrow_is_read_every_2_hours_and_once_more_from_8_30_pm(shop, db, sent):
    recorded(shop, db, sent, ship_by="2026-10-10T06:59:59.000Z")             # Fri Oct 9: tomorrow
    shop.order_pages[OID] = order(ship_by="2026-10-10T06:59:59.000Z")       # still to ship

    def reads(at):
        return ebay.read_open_sales(db, at).get("read")
    assert reads(NOW + 5 * MINUTE) == 0                                       # the read gave it 5 minutes ago
    assert reads(NOW + 2 * HOUR) == 1
    assert db.one("SELECT status_read_at FROM sales")["status_read_at"] == iso(NOW + 2 * HOUR)
    assert reads(NOW + 2 * HOUR + 5 * MINUTE) == 0
    db.execute("UPDATE sales SET status_read_at = ?", (iso(utc(2026, 10, 8, 23, 0)),))      # read at 7:00 PM
    assert reads(utc(2026, 10, 9, 0, 29)) == 0                                # 8:29 PM: an hour and a half after
    assert reads(utc(2026, 10, 9, 0, 30)) == 1                                # 8:30 PM: before the 9 PM list
    assert reads(utc(2026, 10, 9, 0, 35)) == 0


def test_an_order_ebay_doesnt_have_is_left_alone_and_asked_again_in_2_hours(shop, db, sent):
    recorded(shop, db, sent)
    later = NOW + 25 * HOUR
    assert ebay.read_open_sales(db, later) == {"read": 0, "missing": 1, "tied": 0}
    assert ebay.read_open_sales(db, later + 5 * MINUTE) == {"read": 0}
    assert ebay.read_open_sales(db, later + 2 * HOUR) == {"read": 0, "missing": 1, "tied": 0}
    assert shop.count("order") == 2 and db.one("SELECT shipped_at FROM sales")["shipped_at"] is None


def test_ebay_away_ends_the_run_and_the_next_one_asks_again(shop, db, sent):
    recorded(shop, db, sent)
    later = NOW + 25 * HOUR
    shop.order_status = 503
    assert ebay.read_open_sales(db, later) == {"read": 0, "missing": 0, "tied": 0, "why": "HTTP 503"}
    shop.order_status, shop.order_pages[OID] = 200, order()
    assert ebay.read_open_sales(db, later + 5 * MINUTE) == {"read": 1, "missing": 0, "tied": 1}
    shop.tokens.clear()                                                       # eBay forgot the token it gave
    db.execute("UPDATE sales SET status_read_at = ?", (iso(NOW),))
    core.put_setting(db, ebay.ORDER_TRIED, "{}")
    assert ebay.read_open_sales(db, later + 10 * MINUTE)["why"] == "HTTP 401"
    assert core.setting(db, ebay.TOKEN + "user") is None                       # the next run mints another


def test_an_unpaid_order_is_read_by_getorders_never_by_its_own_order(db, live, fake_ebay, sent):
    assert connect(db)[0] == 200
    seed(db, sites=SITES4, urls={**URLS, "ebay": EBAY_URL}, ids={**IDS, "ebay": LISTING})
    fake_ebay.trading = [unpaid_order()]
    commit = utc(2026, 10, 8, 22, 37, 18)
    ebay.tick(db, commit + 5 * MINUTE)
    s = db.one("SELECT * FROM sales")
    assert (s["payment"], s["status_seen"], s["status_via"], s["status_read_at"]) == (
        "unpaid", "to_ship", "api", iso(commit + 5 * MINUTE))
    ebay.tick(db, commit + 30 * HOUR)
    assert fake_ebay.count("order") == 0                     # the Fulfillment API never shows an order not paid
    fake_ebay.trading[0].update(status="Cancelled", cancel="CancelClosedForCommitment")
    ebay.tick(db, commit + 31 * HOUR)
    s = db.one("SELECT * FROM sales")
    assert (s["status"], s["status_seen"]) == ("cancelled", "cancelled")
    assert json.loads(s["status_moved"]) == {"status": "cancelled", "via": "api", "at": iso(commit + 31 * HOUR)}


# --- 5. the 9 PM list ------------------------------------------------------------------------------------------------

def test_a_package_whose_status_nothing_read_today_says_so_in_one_line(db, live, sent):
    sale(db, "s_read", "poshmark", "Zara Kelly Green Satin Blouse", ny(18, 0, SAT), order_id=ZARA)
    sale(db, "s_old", "vinted", "Club Monaco Cashmere Crewneck", ny(18, 0, date(2026, 11, 25)))
    sale(db, "s_never", "depop", "Frame Le High Straight Jeans", ny(18, 0, SAT))
    sale(db, "s_row", "depop", "Hunter Chelsea Rain Boots", ny(18, 0, SAT), order_id="480013913121")
    report(db, "poshmark", {"order_id": ZARA, "status": "to_ship"}, at=ny(20, 31))      # read tonight
    report(db, "vinted", {"sale_id": "s_old", "status": "to_ship", "via": "chat", "read_at": iso(ny(15, 10, THU))},
           at=ny(15, 12, THU), per_sale=True)                                          # last read Thursday
    db.execute("INSERT INTO orders (marketplace, order_id, sale_id, status, last_seen, first_seen) VALUES ('depop', "
               "'480013913121', 's_row', 'to_ship', ?, ?)", (iso(ny(20, 33)), iso(ny(20, 33))))   # an order row seen today
    text = the_list(db, sent)
    assert "⚠️ status not read since Thu Nov 26, 3:10 PM" in block_of(text, "Club Monaco Cashmere Crewneck")
    assert "⚠️ status never read on the site" in block_of(text, "Frame Le High Straight Jeans")
    for title in ("Zara Kelly Green Satin Blouse", "Hunter Chelsea Rain Boots"):
        assert "⚠️" not in block_of(text, title)
    assert text.count("⚠️ status") == 2 and "4 packages" in text                       # the counts as before
    lines = block_of(text, "Frame Le High Straight Jeans").splitlines()
    assert lines[-2:] == ["⚠️ status never read on the site", "🏷 Sold orders & labels"]    # just above its label


def test_the_reads_that_took_sales_off_the_list_today_are_its_footer(db, live, sent):
    sale(db, "s_open", "depop", "Frame Le High Straight Jeans", ny(18, 0, SAT))       # still to ship: the list
    item(db, "i_birk", "Birkenstock Rio Kids Sandals, Toddler size 8, New with Tags")
    sale(db, "s_birk", "vinted", "Birkenstock Rio", ny(10, 0, THU), item_id="i_birk")
    sale(db, "s_loft", "poshmark", "Loft Cropped Utility Jacket", ny(12, 0, THU), order_id=LOFT)
    sale(db, "s_chat", "vinted", "H&M <Studio> Wool Coat", ny(12, 0, THU))
    sale(db, "s_ebay", "ebay", "Zara TRF Leather Moto Jacket", ny(12, 0, THU), order_id="21-15038-17628")
    sale(db, "s_yday", "depop", "Moved Yesterday", ny(12, 0, THU))
    sale(db, "s_hers", "depop", "Shipped By Her Word", ny(12, 0, THU))
    report(db, "depop", {"sale_id": "s_yday", "status": "shipped", "via": "order page"}, at=ny(18, 0, SAT),
           per_sale=True)
    report(db, "vinted", {"sale_id": "s_birk", "status": "shipped", "via": "transaction", "read_at": iso(ny(18, 10))},
           at=ny(18, 12), per_sale=True)
    report(db, "vinted", {"sale_id": "s_chat", "status": "cancelled", "via": "chat"}, at=ny(19, 5), per_sale=True)
    orders.sweep(db, "ebay", [{"order_id": "21-15038-17628", "status": "shipped"}], ny(19, 30), ny(19, 30), "live",
                 via=orders.API)
    report(db, "poshmark", {"order_id": LOFT, "status": "delivered"}, at=ny(20, 31))
    report(db, "depop", {"sale_id": "s_yday", "status": "shipped", "via": "order page"}, at=ny(20, 33),
           per_sale=True)                                                              # read again today: no move
    call(db, "POST", "/mac-event", {"kind": "shipped", "words": "shipped by her word"}, now=ny(20, 40))
    before = len(sent)
    timers.night_list(db, NINE_PM, "live")
    [raw] = [t for chat, t, _ in sent[before:] if chat == "group"]
    text = plain(raw)
    footer = text.split("──────────────")[1]
    moved = [ln for ln in footer.splitlines() if ln.startswith("✓ ") and "drop off" not in ln]
    assert moved == ["✓ Birkenstock Rio Kids Sandals — shipped (Vinted, the sale's own page, 6:10 PM)",
                     "✓ H&M <Studio> Wool Coat — cancelled (Vinted chat, 7:05 PM)",
                     "✓ Zara TRF Leather Moto Jacket — shipped (eBay, 7:30 PM)",
                     "✓ Loft Cropped Utility Jacket — delivered (Poshmark's sold orders, 8:31 PM)"]
    assert footer.index("drop off by themselves") < footer.index("✓ Birkenstock") < footer.index("🔎 Checked")
    assert "H&amp;M &lt;Studio&gt; Wool Coat" in raw and "<Studio>" not in raw         # escaped
    assert "1 package" in text and "1. Frame Le High Straight Jeans" in text


def test_a_site_whose_sold_orders_are_stale_but_whose_sales_were_read_one_by_one_today_is_checked_that_way(db, live,
                                                                                                         sent):
    sale(db, "s_truck", "vinted", "Little blue truck", ny(9, 0, SAT))
    core.heartbeat(db, "orders:vinted", {}, ny(14, 0, NOV22))
    core.heartbeat(db, "orders:poshmark", {}, ny(20, 31))
    core.heartbeat(db, "orders:depop", {}, ny(20, 33))
    first = the_list(db, sent)                                     # a week back names its date, never just "Sun"
    assert "⚠️ Vinted not checked since Sun Nov 22, 2:00 PM — its sales may be out of date." in first
    db.execute("DELETE FROM settings WHERE key = ?", (shiplist.SENT_ON,))
    report(db, "vinted", {"sale_id": "s_truck", "status": "to_ship", "via": "transaction"}, at=ny(20, 35),
           per_sale=True)
    text = the_list(db, sent)
    assert "🔎 Checked on the sites: Vinted 8:35 PM — each sale's own page" in text
    assert "Vinted not checked" not in text and "⚠️ status" not in text


def test_the_footer_keeps_every_message_under_telegrams_limit_and_says_ten_moves_at_most(db, live, sent):
    for n in range(24):
        sale(db, f"s{n:02d}", "ebay", f"{'Wool ' * 8}{n}", ny(9, 0, SAT), order_id=f"12-{n:05d}-22222")
    for n in range(12):
        sale(db, f"m{n:02d}", "vinted", f"A Long Title Of A Parcel That Went Out {n:02d}", ny(9, 0, SAT))
        report(db, "vinted", {"sale_id": f"m{n:02d}", "status": "shipped", "via": "transaction"},
               at=ny(17, 0) + n * MINUTE, per_sale=True)
    before = len(sent)
    timers.night_list(db, NINE_PM, "live")
    pages = [t for chat, t, _ in sent[before:] if chat == "group"]
    assert len(pages) >= 2
    for raw in pages:
        assert shiplist.visible(raw) <= shiplist.MAX_CHARS and raw.count("<blockquote>") == raw.count("</blockquote>")
    last = plain(pages[-1])
    moved = [ln for ln in last.splitlines() if ln.startswith("✓ A Long Title")]
    assert len(moved) == 10 and "✓ … and 2 more" in last
    assert re.findall(r"^\d+\. ", "\n".join(plain(p) for p in pages), re.M).__len__() == 24


# --- 6. GetBestOffers: eBay's 20140 is "no Best Offer" -----------------------------------------------------------

@pytest.mark.parametrize("code, pending", [("20140", 0), ("20138", 0), ("20801", 0), ("20137", None), ("20136", None),
                                           ("10007", None)])
def test_ebays_answer_for_a_listing_without_offers_is_none_open_and_nothing_else_is(db, live, fake_ebay, code,
                                                                                  pending):
    """20140 "Best Offers Not Found. — No best offers found for your criteria." (eBay's answer for three of our live
    listings, 2026-11-29, for Active, All and no status alike); 20138 / 20801: a listing that takes no offer (eBay's
    docs). 20137 (the feature unavailable for a while) and 20136 (RespondToBestOffer's, the old guess) are not "none"."""
    assert connect(db)[0] == 200
    fake_ebay.offers_errors = [code]
    status, body, _ = call(db, "GET", "/ebay/relist-check", query={"listing_id": LISTING})
    assert status == 200 and body["pending_offers"] == pending
    assert body["offers_error"] == (None if pending == 0 else f"GetBestOffers: eBay error {code}")
    assert relistcheck.NO_OFFERS[0] == "20140"


def test_a_listing_with_no_offer_as_ebay_really_answers_it_is_zero(db, live, fake_ebay):
    assert connect(db)[0] == 200
    assert fake_ebay.no_offers_code == "20140"                                # the fake answers as eBay did live
    status, body, _ = call(db, "GET", "/ebay/relist-check", query={"listing_id": LISTING})
    assert (body["pending_offers"], body["offers_error"]) == (0, None)
