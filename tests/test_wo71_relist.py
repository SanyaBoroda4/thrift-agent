"""WO71 — the day-30 relist (the owner, 2026-11-27: "if the item is not sold for one month I want agent to delete and
relist as a new one using initial price without the discount"; thrift_agent/relistcycle.py, relistsites.py): her own
price per site (never a price the agent dropped; a raise of hers kept, a hand cut named and undone unless she says
keep it; eBay's worked out from her Poshmark price), who is due and ten items a day, the gate (a practice run and a
readable site, or nothing is deleted anywhere), one site's turn (ours, not sold, nobody in the middle of it —
unreadable is never "none" — then the recorded dialog pressed once, gone by the site's own data, and only then the
row back in line), the follow-up (the old listing `relisted`, the card, the cut's stage back to 0, ONE group line a
day), her words ('no relist', 'keep her lower price …'), the roll-out plan, the practice run. The sites are stand-ins
(`Site`): nothing reaches a real one; the schedule's own tests are test_wo71_schedule.py."""
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_crosslist_flow import TITLE, _item, _settings
from test_wo41 import NOW, URLS, iso

from thrift_agent import approve, crosslist, notify, pricedrop
from thrift_agent import relistcycle as rc
from thrift_agent import relistsites as rs
from thrift_agent.db import DB, loads
from thrift_agent.ebay import prices as ebay_prices

# WO74 §8 5: Poshmark is never relisted any more — these test the 30-day cycle's machinery (Depop, Vinted and
# eBay still use it) with Poshmark as their example site, so Poshmark's relists stay on here
pytestmark = pytest.mark.posh_relists

ADDRESS = {**URLS, "ebay": "https://www.ebay.com/itm/407356788214"}
EBAY_FIELDS = {"category_ids": ["11450"], "shipping": {"buyer_pays": 6.0}, "quote": {"tax_rate": 0.07}}
WINDOW = {"text": "Delete listing? This can't be undone.", "buttons": ["Cancel", "Delete listing"]}
TOMORROW = "2026-11-21T19:05:00+00:00"      # the next New York day's 2:05 PM (NOW is 10:00 AM there)


@pytest.fixture(autouse=True)
def _clock_at_now(monkeypatch):
    monkeypatch.setattr(rc, "_now", lambda: NOW)
    monkeypatch.setattr(pricedrop, "_now", lambda: NOW)


@pytest.fixture
def said(monkeypatch):
    from thrift_agent.ebay import backfill
    out = SimpleNamespace(group=[], ops=[], cards=[])
    monkeypatch.setattr(notify, "group", out.group.append)
    monkeypatch.setattr(notify, "say", out.ops.append)
    monkeypatch.setattr(backfill, "_to_group", lambda s, text, silent: out.group.append((text, silent)))
    monkeypatch.setattr(crosslist, "refresh_card", lambda s, db, iid: out.cards.append(iid))
    return out


@pytest.fixture
def s(tmp_path):
    s = _settings(tmp_path)
    s.data["relist_cycle"] = {"enabled": True, "start": None, "per_day": 10}
    return s


@pytest.fixture
def db(s):
    return DB(s.path("db"))


class Site(rs.Adapter):
    """One site as the cycle meets it: what a look sees, whether a delete leaves the listing gone."""

    def __init__(self, name, needs_practice=True):
        self.name, self.needs_practice = name, needs_practice
        self.seen = {"state": "live", "ours": True, "busy": [], "unknown": []}
        self.gone = {"gone": True}
        self.practised = {"ok": True, "why": None, "window": dict(WINDOW)}
        self.cannot_read = None
        self.looks, self.deletes, self.practices = [], [], []

    def unread(self, db):
        return self.cannot_read

    async def look(self, s, db, poster, ctx, listing, title, now):
        self.looks.append(listing["url"])
        if isinstance(self.seen, Exception):
            raise self.seen
        return {**self.seen, "busy": list(self.seen.get("busy") or []), "unknown": list(self.seen.get("unknown") or [])}

    async def practice(self, s, db, poster, ctx, listing, shots):
        self.practices.append(listing["url"])
        return dict(self.practised)

    async def delete(self, s, db, poster, ctx, listing, record, shots):
        self.deletes.append((listing["url"], record.get("window")))
        if isinstance(self.gone, Exception):
            raise self.gone
        return dict(self.gone)


@pytest.fixture
def sites(db, monkeypatch):
    """Every site ready: readable, its practice run passed."""
    out = {mp: Site(mp, needs_practice=mp != "ebay") for mp in rc.ORDER}
    monkeypatch.setattr(rs, "ADAPTERS", out)
    for mp in ("poshmark", "depop", "vinted"):
        rc.record_practice(db, mp, {"ok": True, "window": dict(WINDOW)})
    return out


def up(db, seq=1, price=40, days=40, on=("poshmark", "depop", "vinted"), **age) -> str:
    """An item live on `on` for `days` days (a site's own age by its name: `ebay=15`), at her approved `price`."""
    iid = _item(db, seq)
    db.set_item(iid, status="posted", owner_price=price)
    for mp in on:
        t = NOW - timedelta(days=age.get(mp, days))
        db.upsert_listing(iid, mp, status="posted", url=f"{ADDRESS[mp]}?item={seq}", posted_at=iso(t), price=price,
                          **({"fields_json": {**EBAY_FIELDS, "base_price": price}} if mp == "ebay" else {}))
    return iid


def change(db, iid, mp, old, new, days_ago=10.0, stage="auto_1") -> None:
    """A price change of the agent's own that went through: the price the site showed right before, the price set."""
    t = iso(NOW - timedelta(days=days_ago))
    n = db.conn.execute("SELECT COUNT(*) FROM price_changes").fetchone()[0]
    db.conn.execute("INSERT INTO price_changes (id, item_id, marketplace, stage, old_price, new_price, pct, status, "
                    "due_at, done_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"pc_{n}", iid, mp, stage, old, new, 10.0, "done", t, t, t, t))
    db.upsert_listing(iid, mp, price_live=new)


def own(db, iid, mp, kept=None) -> dict:
    return rc.own_price(db, db.item(iid), db.listing(iid, mp), kept)


def turn(s, db, site, now=NOW) -> bool:
    return asyncio.run(rc.run_one(s, db, site, None, None, None, now))


def site_row(db, iid, mp, cycle=1):
    return db.conn.execute("SELECT * FROM relist_sites WHERE item_id=? AND marketplace=? AND cycle=?",
                           (iid, mp, cycle)).fetchone()


def states(db, iid, cycle=1) -> dict:
    return {r["marketplace"]: r["state"] for r in db.conn.execute(
        "SELECT marketplace, state FROM relist_sites WHERE item_id=? AND cycle=?", (iid, cycle))}


def cycle_state(db, iid, cycle=1) -> str:
    return db.conn.execute("SELECT state FROM relist_cycles WHERE item_id=? AND cycle=?", (iid, cycle)).fetchone()[0]


def posted_again(db, iid, mp, when=NOW, price=None) -> str:
    """The queue's own work, done: the row's new listing is live."""
    url = f"{ADDRESS[mp]}?item=new-{mp}-{when:%m%d}"
    db.upsert_listing(iid, mp, status="posted", url=url, posted_at=iso(when), error=None,
                      **({"price": price} if price is not None else {}))
    if mp == "poshmark":
        db.set_item(iid, status="posted")
    return url


def events(db, kind) -> list[dict]:
    return [loads(r[0]) or {} for r in db.conn.execute("SELECT detail FROM events WHERE kind=? ORDER BY rowid", (kind,))]


# ---------------------------------------------------------------- her own price

def test_her_own_price_is_the_approved_one_never_a_price_the_agent_dropped(db):
    iid = up(db, price=40)
    assert own(db, iid, "poshmark") == {"price": 40, "shown": 40, "live": None, "hand_raise": False, "hand_cut": False}
    change(db, iid, "poshmark", 40, 36)                     # the agent's own cut: the site shows $36
    got = own(db, iid, "poshmark")
    assert (got["price"], got["live"], got["hand_raise"], got["hand_cut"]) == (40, 36.0, False, False)
    change(db, iid, "depop", 40, 36, days_ago=20)           # WO41's two cuts: still her $40
    change(db, iid, "depop", 36, 32, days_ago=5, stage="auto_2")
    assert own(db, iid, "depop")["price"] == 40 and not own(db, iid, "depop")["hand_cut"]


def test_a_price_she_raised_by_hand_is_kept_and_one_she_lowered_goes_back_up(db):
    """The live records of 2026-11-27: her card price $35, the site at $75 before the agent's cut; her $40 jeans at
    $35 before it; a price she lowered again after it."""
    raised = up(db, seq=1, price=35)
    change(db, raised, "poshmark", 75, 67)
    assert own(db, raised, "poshmark") == {"price": 75, "shown": 75, "live": 67.0, "hand_raise": True, "hand_cut": False}
    lowered = up(db, seq=2, price=40)
    change(db, lowered, "poshmark", 35, 31)
    got = own(db, lowered, "poshmark")
    assert (got["price"], got["hand_cut"], got["hand"], got["hand_raise"]) == (40, True, 35.0, False)
    after = up(db, seq=3, price=40)
    change(db, after, "vinted", 25, 22)
    db.upsert_listing(after, "vinted", price_live=20)       # … and again by hand after the cut
    assert (own(db, after, "vinted")["price"], own(db, after, "vinted")["hand"]) == (40, 20.0)
    no_cut_yet = up(db, seq=4, price=40)
    db.upsert_listing(no_cut_yet, "depop", price_live=55)   # no change of ours at all: the site's price is hers
    assert own(db, no_cut_yet, "depop")["price"] == 55 and own(db, no_cut_yet, "depop")["hand_raise"]


def test_her_price_from_telegram_is_her_newest_word(db):
    """A cut ($40 → $36), then her "price 30": the $40 read before the cut is no raise of hers by hand."""
    iid = up(db, price=40)
    change(db, iid, "poshmark", 40, 36, days_ago=12)
    change(db, iid, "poshmark", 36, 30, days_ago=3, stage="owner")
    db.set_item(iid, owner_price=30)
    got = own(db, iid, "poshmark")
    assert (got["price"], got["hand_raise"], got["hand_cut"]) == (30, False, False)
    earlier = up(db, seq=2, price=50)                       # a hand raise BEFORE her word: her word is newer
    change(db, earlier, "depop", 80, 72, days_ago=12)
    change(db, earlier, "depop", 72, 50, days_ago=3, stage="owner")
    assert own(db, earlier, "depop")["price"] == 50 and not own(db, earlier, "depop")["hand_raise"]


def test_keep_her_lower_price_keeps_the_one_she_set_not_the_agents_cut_of_it(db, said):
    iid = up(db, price=40)
    change(db, iid, "poshmark", 35, 31)
    assert rc.keep_lower(db, "tory burch flats") == (iid, TITLE, ["poshmark"])
    got = own(db, iid, "poshmark")
    assert (got["price"], got["shown"], got["hand_cut"], got["kept_lower"]) == (35, 35, False, True)
    assert own(db, iid, "depop")["price"] == 40             # only the site she lowered
    assert rc.keep_lower(db, "no such words") is None and rc.keep_lower(db, "") is None
    twin = up(db, seq=2, price=40)
    change(db, twin, "vinted", 30, 27)
    assert rc.keep_lower(db, "tory burch") == "several"     # two items with a hand cut match: never a guess
    assert rc.kept_lower(db) == {iid: ["poshmark"]}


def test_ebays_price_is_worked_out_from_her_poshmark_price(db):
    """WO57: never typed, the same profit as Poshmark. The backfill took each item's Poshmark price of that day."""
    row = dict(EBAY_FIELDS)                                 # (ebay_prices takes a listing row or its fields)
    assert ebay_prices.for_base(row, 75) > ebay_prices.for_base(row, 40) > ebay_prices.for_base(row, 35)
    raised = up(db, seq=1, price=35, on=("poshmark", "ebay"), ebay=45)
    change(db, raised, "poshmark", 75, 67)
    change(db, raised, "ebay", ebay_prices.for_base(row, 75), ebay_prices.for_base(row, 67))
    got = own(db, raised, "ebay")
    assert (got["price"], got["shown"]) == (75, ebay_prices.for_base(row, 75))       # her $75 there, not the card's $35
    assert not got["hand_raise"] and not got["hand_cut"]    # eBay's own first price was the formula's, never hers
    lowered = up(db, seq=2, price=40, on=("poshmark", "ebay"), ebay=45)
    change(db, lowered, "poshmark", 35, 31)
    change(db, lowered, "ebay", 35, 31)                     # the backfill's base was her hand price on Poshmark
    got = own(db, lowered, "ebay")
    assert (got["price"], got["shown"], got["hand_cut"]) == (40, ebay_prices.for_base(row, 40), False)
    kept = own(db, lowered, "ebay", {lowered: ["poshmark"]})                         # "keep her lower price": eBay follows
    assert (kept["price"], kept["shown"]) == (35, ebay_prices.for_base(row, 35))
    alone = up(db, seq=3, price=120, on=("depop", "ebay"), ebay=45)                  # not on Poshmark: her card price
    assert own(db, alone, "ebay")["price"] == 120
    hand = up(db, seq=4, price=50, on=("poshmark", "ebay"), ebay=45)
    db.upsert_listing(hand, "ebay", price=48, price_live=60)                         # raised on eBay itself by hand
    got = own(db, hand, "ebay")
    assert got["hand_raise"] and got["shown"] >= 60 and ebay_prices.for_base(row, got["price"] - 1) < 60
    db.upsert_listing(hand, "ebay", price=48, price_live=30)                         # … or lowered there by hand
    got = own(db, hand, "ebay")
    assert (got["price"], got["hand_cut"], got["hand"]) == (50, True, 30.0)
    kept = own(db, hand, "ebay", {hand: ["ebay"]})
    assert kept["kept_lower"] and kept["shown"] <= 30 < ebay_prices.for_base(row, kept["price"] + 1)


# ---------------------------------------------------------------- who is due, ten a day, the gate

def test_due_is_day_30_of_the_clock_the_longest_overdue_first(s, db):
    older = up(db, seq=1, days=50)
    old = up(db, seq=2, days=31)
    young = up(db, seq=3, days=29)
    sold = up(db, seq=4, days=60)
    db.upsert_listing(sold, "depop", status="sold")
    excluded = up(db, seq=5, days=60)
    rc.exclude(db, excluded)
    test_item = up(db, seq=6, days=60)
    db.set_item(test_item, test=1)
    no_drop = up(db, seq=7, days=45)                        # her 'no drop' is about the cut, never the relist
    pricedrop.exclude(db, no_drop)
    assert rc.due(s, db, NOW) == [(older, NOW - timedelta(days=20)), (no_drop, NOW - timedelta(days=15)),
                                  (old, NOW - timedelta(days=1))]
    assert young not in [i for i, _ in rc.due(s, db, NOW + timedelta(hours=23))]
    assert young in [i for i, _ in rc.due(s, db, NOW + timedelta(days=1))]
    assert rc.excluded(db, db.item(excluded)) == "the owner said no relist"


def test_ten_items_a_new_york_day_and_nothing_before_the_start(s, db, sites, said):
    items = [up(db, seq=n, days=60 - n) for n in range(1, 13)]
    s.data["relist_cycle"]["enabled"] = False
    assert rc.plan(s, db, NOW) == []                        # the switch is off
    s.data["relist_cycle"].update(enabled=True, start="2026-11-21T14:00:00-05:00")
    assert rc.plan(s, db, NOW) == [] and not rc.on(s, NOW)  # … and not before its start
    at = NOW + timedelta(days=1, hours=4, minutes=1)        # 2:01 PM New York, the start's day
    assert rc.plan(s, db, at) == items[:10]                 # the longest overdue first
    assert rc.plan(s, db, at + timedelta(hours=5)) == []    # the same New York day: no more
    assert rc.plan(s, db, at + timedelta(days=1)) == items[10:]
    assert rc.started_on(s, db, "2026-11-21") == 10 and said.ops == []
    assert set(states(db, items[0]).values()) == {"due"} and cycle_state(db, items[0]) == "running"
    assert rc.plan(s, db, at + timedelta(days=2)) == []     # each has its cycle under way: never started twice


def test_a_site_not_ready_waits_alone_the_others_go_ahead(s, db, sites, said):
    """The owner, 2026-11-27: an item goes ahead on the sites that are clear. Only the practice run (the exact delete
    buttons) holds a site back; a reader not proven no longer does — doubt relists."""
    a, b = up(db, seq=1), up(db, seq=2)
    rc.record_practice(db, "vinted", None)                  # no practice run on Vinted
    sites["depop"].cannot_read = "its offers can't be read yet"   # a reader not proven: no longer a reason
    assert rc.ready(s, db, "depop") is None and rc.ready(s, db, "vinted") is not None
    assert sorted(rc.plan(s, db, NOW)) == sorted([a, b]) and rc.plan(s, db, NOW + timedelta(hours=2)) == []
    assert said.ops == ["♻️ Fresh listings go ahead without Vinted (no practice run yet (its delete dialog isn't "
                        "recorded)) until its delete is practised."]
    assert turn(s, db, "poshmark") is True and turn(s, db, "depop") is True
    assert turn(s, db, "vinted") is False and sites["vinted"].looks == []        # Vinted's listing stays as it is
    first = min(a, b)                                       # the turn takes the cycles in order of their item
    assert states(db, first) == {"poshmark": "deleted", "depop": "deleted", "vinted": "due"}
    rc.record_practice(db, "vinted", {"ok": False, "why": "Cancel didn't close the dialog", "window": WINDOW})
    assert rc.ready(s, db, "vinted") == "its practice run didn't pass (Cancel didn't close the dialog)"
    assert rc.ready(s, db, "ebay") is None                  # eBay's is an API call: no dialog to practise
    rc.record_practice(db, "vinted", {"ok": True, "window": WINDOW})
    assert turn(s, db, "vinted") is True and states(db, first)["vinted"] == "deleted"   # once practised: it goes
    for mp in ("poshmark", "depop", "vinted"):              # every site's practice gone: nothing is started at all
        rc.record_practice(db, mp, None)
    up(db, seq=3)
    assert rc.plan(s, db, NOW + timedelta(days=1)) == []


def test_a_listing_not_a_month_old_stays_and_one_she_listed_by_hand_is_never_touched(s, db, sites, said):
    """Live 2026-11-27: every eBay listing came with the backfill, weeks after the others — one that very morning."""
    from thrift_agent.ebay import backfill
    iid = up(db, on=("poshmark", "depop", "vinted", "ebay"), ebay=15)
    db.kv_set(backfill.KEY, json.dumps({"items": {iid: {"n": 1, "queued_at": iso(NOW - timedelta(days=15))}}}))
    db.upsert_listing(iid, "vinted", error="listed by hand (the owner)")
    assert rc.plan(s, db, NOW) == [iid]
    assert states(db, iid) == {"poshmark": "due", "depop": "due", "vinted": "left", "ebay": "left"}
    assert site_row(db, iid, "ebay")["why"] == "posted 15 days ago — not a month old: it goes with the next cycle"
    assert site_row(db, iid, "vinted")["why"] == "hers: listed by hand — never touched"
    for mp in rc.ORDER:
        turn(s, db, mp)
    assert sites["ebay"].deletes == [] and sites["vinted"].deletes == [] and sites["ebay"].looks == []
    assert db.listing(iid, "ebay")["status"] == "posted" and db.listing(iid, "vinted")["status"] == "posted"
    only_young = up(db, seq=2, on=("ebay",), ebay=3)        # nothing of it is a month old: no cycle at all
    assert rc.start(s, db, only_young, NOW, NOW) is None and only_young not in [i for i, _ in rc.due(s, db, NOW)]


# ---------------------------------------------------------------- one site's turn

def test_a_due_listing_is_looked_at_deleted_and_only_then_put_back_in_line(s, db, sites, said):
    iid = up(db, price=35)
    change(db, iid, "poshmark", 75, 67)                     # her own $75 there
    old = {mp: db.listing(iid, mp)["url"] for mp in ("poshmark", "depop", "vinted")}
    assert rc.plan(s, db, NOW) == [iid]
    assert turn(s, db, "poshmark") is True
    assert sites["poshmark"].looks == [old["poshmark"]] and sites["poshmark"].deletes == [(old["poshmark"], WINDOW)]
    row = db.listing(iid, "poshmark")
    assert (row["status"], row["url"], row["listing_id"], row["attempts"], row["price_live"]) == ("queued", None, None, 0, None)
    assert row["error"] == "relisting: cycle 1 — the old listing was deleted, the new one is on its way"
    fields = loads(row["fields_json"])
    assert (fields["relisted_from"], fields["cycle"], fields["relist_price"]) == (old["poshmark"], 1, 75)
    assert db.item(iid)["status"] == "ready"                # Poshmark's queue takes ready items
    assert rc.price_for(db, iid, "poshmark") == 75 and rc.price_for(db, iid, "depop") is None
    kept = site_row(db, iid, "poshmark")
    assert (kept["state"], kept["old_url"], kept["old_price"], kept["price"]) == ("deleted", old["poshmark"], 67.0, 75)
    assert turn(s, db, "poshmark") is False                 # nothing more for Poshmark until its new listing is up
    assert turn(s, db, "depop") is True
    assert site_row(db, iid, "depop")["sku"] == f"{iid}-r1"  # Depop refuses a SKU used before
    from thrift_agent import relist
    assert relist.depop_sku(db, iid) == f"{iid}-r1" and rc.price_for(db, iid, "depop") == 35
    assert db.listing(iid, "vinted")["status"] == "posted" and sites["vinted"].deletes == []     # its own worker's turn
    assert [e["site"] for e in events(db, "relist_deleted")] == ["poshmark", "depop"] and said.ops == []


@pytest.mark.parametrize("seen,why", [
    ({"state": "other", "why": "Poshmark shows it not_for_sale"}, "Poshmark shows it not_for_sale"),
    ({"state": "gone", "why": "Poshmark's page answers 404 (the photo check settles it)"},
     "Poshmark's page answers 404 (the photo check settles it)"),
    ({"state": "live", "ours": True, "reserved": ["Poshmark shows it reserved"]},
     "a sale in progress: Poshmark shows it reserved")])
def test_a_sale_in_progress_or_a_listing_not_for_sale_waits_for_tomorrow(s, db, sites, said, seen, why):
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["poshmark"].seen = seen
    assert turn(s, db, "poshmark") is True and sites["poshmark"].deletes == []
    row = site_row(db, iid, "poshmark")
    assert (row["state"], row["why"], row["skip_until"]) == ("skipped", why, TOMORROW)
    assert db.listing(iid, "poshmark")["status"] == "posted" and db.item(iid)["status"] == "posted"
    assert turn(s, db, "poshmark", NOW + timedelta(hours=8)) is False and len(sites["poshmark"].looks) == 1
    sites["poshmark"].seen = {"state": "live", "ours": True}
    assert turn(s, db, "poshmark", NOW + timedelta(days=1, hours=4, minutes=6)) is True      # tomorrow, 2:06 PM
    assert states(db, iid)["poshmark"] == "deleted" and said.ops == []
    assert rc.started_on(s, db, "2026-11-20") == 1          # looked at again tomorrow: no second item of the day


@pytest.mark.parametrize("seen", [
    {"state": "live", "ours": True, "interest": ["it is in a buyer's bundle"]},
    {"state": "live", "ours": True, "interest": ["a buyer's comment Thu Nov 19"]},
    {"state": "live", "ours": True, "interest": ["a buyer's conversation Thu Nov 19"]},
    {"state": "live", "ours": True, "unknown": ["its buyers' bundles couldn't be read"]},
    {"state": "live", "ours": None, "unknown": ["its page couldn't be read"]},
    TimeoutError("no answer")])
def test_doubt_or_a_buyers_interest_never_holds_a_relist(s, db, sites, said, seen):
    """The owner, 2026-11-27: "if there is any doubt, it is always better to delete and relist" — a buyer's bundle,
    comment or chat, and anything unreadable: deleted and posted again all the same (said in the item's events)."""
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["poshmark"].seen = seen
    assert turn(s, db, "poshmark") is True and len(sites["poshmark"].deletes) == 1
    assert states(db, iid)["poshmark"] == "deleted" and db.listing(iid, "poshmark")["status"] == "queued"
    noted = events(db, "relist_despite")
    assert len(noted) == 1 and (noted[0]["interest"] or noted[0]["unknown"]) and said.ops == []


def test_an_open_offer_waits_two_days_at_most_then_the_listing_is_relisted(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["depop"].seen = {"state": "live", "ours": True, "busy": ["1 open offer"]}
    assert turn(s, db, "depop") is True and sites["depop"].deletes == []
    row = site_row(db, iid, "depop")
    assert row["state"] == "skipped" and row["offer_since"] == iso(NOW) and row["skip_until"] == TOMORROW
    assert row["why"].startswith("an open offer: 1 open offer (waited for until ")
    assert turn(s, db, "poshmark") is True and states(db, iid)["poshmark"] == "deleted"   # the other sites go ahead
    posted_again(db, iid, "poshmark", NOW + timedelta(minutes=5))      # (up again: WO71's brake stays off)
    day1 = NOW + timedelta(days=1, hours=4, minutes=6)
    assert turn(s, db, "depop", day1) is True and sites["depop"].deletes == []            # still within the 2 days
    assert site_row(db, iid, "depop")["offer_since"] == iso(NOW)                          # since its first sight
    day2 = NOW + timedelta(days=2, hours=4, minutes=6)
    assert turn(s, db, "depop", day2) is True and len(sites["depop"].deletes) == 1         # 2 days: relisted anyway
    assert states(db, iid)["depop"] == "deleted"
    assert events(db, "relist_offer_waited")[0]["since"] == iso(NOW)


def test_an_offer_that_ends_in_a_sale_is_never_relisted(s, db, sites, said):
    iid = up(db, on=("vinted",))
    rc.plan(s, db, NOW)
    sites["vinted"].seen = {"state": "live", "ours": True, "busy": ["an offer in a conversation Thu Nov 19"]}
    assert turn(s, db, "vinted") is True and sites["vinted"].deletes == []
    sites["vinted"].seen = {"state": "sold"}                # the offer was accepted: sold
    assert turn(s, db, "vinted", NOW + timedelta(days=2, hours=4, minutes=6)) is True
    assert states(db, iid) == {"vinted": "left"} and sites["vinted"].deletes == []
    assert db.listing(iid, "vinted")["status"] == "posted"  # the sale net records the sale, not the cycle


def test_ebays_free_listings_used_up_wait_for_next_month(s, db, sites, said):
    iid = up(db, on=("poshmark", "ebay"))
    rc.plan(s, db, NOW)
    until = NOW + timedelta(days=11)
    sites["ebay"].seen = {"state": "live", "ours": True, "hold": ["this month's 250 free listings are used up"],
                          "until": until}
    assert turn(s, db, "ebay") is True and sites["ebay"].deletes == []
    assert site_row(db, iid, "ebay")["skip_until"] == iso(until)


def test_sold_on_a_site_is_never_a_relist_anywhere(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["depop"].seen = {"state": "sold"}
    assert turn(s, db, "depop") is True
    assert states(db, iid) == {"poshmark": "left", "depop": "left", "vinted": "left"} and cycle_state(db, iid) == "done"
    assert [turn(s, db, mp) for mp in ("poshmark", "vinted")] == [False, False]
    assert all(site.deletes == [] for site in sites.values())
    assert events(db, "relist_stopped") == [{"cycle": 1, "why": "Depop shows it sold"}]
    by_task = up(db, seq=2)                                 # … and one whose sale our own records already hold
    assert rc.plan(s, db, NOW) == [by_task]                 # (the first isn't started again at once: below)
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, status, fetched_at) VALUES ('t_1', ?, 'vinted', "
                    "'pending', ?)", (by_task, iso(NOW)))
    assert turn(s, db, "poshmark") is True and sites["poshmark"].looks == []
    assert set(states(db, by_task).values()) == {"left"} and said.ops == []
    # Depop showed the first one sold before our records did: its clock is where it was, yet no new cycle on the
    # next turn, nor the next day (live: the housekeeping plans every few minutes) — a week later, if it still
    # isn't recorded sold
    assert [rc.plan(s, db, NOW + timedelta(days=d)) for d in (0, 1, 6)] == [[], [], []]
    assert rc.plan(s, db, NOW + timedelta(days=7, minutes=1)) == [iid]
    assert db.conn.execute("SELECT COUNT(*) FROM relist_cycles WHERE item_id=?", (iid,)).fetchone()[0] == 2


def test_a_listing_that_is_not_the_one_we_recorded_is_left_and_said_once(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["vinted"].seen = {"state": "live", "ours": False, "why": "its title there is “Tory Burch flats — lower price!”"}
    assert turn(s, db, "vinted") is True and sites["vinted"].deletes == []
    assert states(db, iid)["vinted"] == "left" and cycle_state(db, iid) == "running"         # the other sites go on
    assert said.ops == [f"♻️ {TITLE}: Vinted's listing at {ADDRESS['vinted']}?item=1 isn't the one the agent recorded "
                        "(its title there is “Tory Burch flats — lower price!”) — left as it is, not relisted there."]
    assert turn(s, db, "vinted") is False and len(said.ops) == 1
    moved = up(db, seq=2)                                   # the row itself changed since the cycle started
    rc.start(s, db, moved, NOW, NOW)
    db.upsert_listing(moved, "depop", status="delisted", error="gone from Depop (its own data: 404) — not relisted")
    assert turn(s, db, "depop") is True and turn(s, db, "depop") is True                     # the first item's, then it
    assert sites["depop"].looks == [f"{ADDRESS['depop']}?item=1"]                            # never looked at, never deleted
    assert site_row(db, moved, "depop")["why"] == "its row is delisted now — not the listing the cycle started with"


def test_a_dialog_that_changed_presses_nothing_and_asks_for_a_new_practice_run(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["depop"].gone = {"gone": False, "dialog_differs": True,
                           "error": "its buttons are ['Keep', 'Archive', 'Delete']; the practice run recorded "
                                    "['Cancel', 'Delete listing']"}
    assert turn(s, db, "depop") is True
    assert db.listing(iid, "depop")["status"] == "posted" and states(db, iid)["depop"] == "skipped"
    assert rc.practices(db).get("depop") is None
    assert rc.ready(s, db, "depop") == "no practice run yet (its delete dialog isn't recorded)"
    assert len(said.ops) == 1 and said.ops[0].startswith("♻️ Depop's delete dialog changed (its buttons are")
    assert said.ops[0].endswith("nothing was deleted; its practice run is needed again before any relist there.")
    assert turn(s, db, "depop", NOW + timedelta(days=2)) is False and len(sites["depop"].deletes) == 1


def test_a_delete_that_does_not_take_is_pressed_three_times_then_left_to_her(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["vinted"].gone = {"gone": False, "error": "Delete pressed, but Vinted's own list still shows it"}
    assert turn(s, db, "vinted") is True
    row = site_row(db, iid, "vinted")
    assert (row["state"], row["tries"], row["skip_until"]) == ("skipped", 1, iso(NOW + timedelta(minutes=30)))
    assert turn(s, db, "vinted", NOW + timedelta(minutes=29)) is False
    sites["vinted"].gone = RuntimeError("the tab went away")
    assert turn(s, db, "vinted", NOW + timedelta(minutes=31)) is True and site_row(db, iid, "vinted")["tries"] == 2
    assert turn(s, db, "vinted", NOW + timedelta(minutes=62)) is True and site_row(db, iid, "vinted")["tries"] == 3
    assert said.ops == [] and db.listing(iid, "vinted")["status"] == "posted" and states(db, iid)["vinted"] == "skipped"
    assert turn(s, db, "vinted", NOW + timedelta(minutes=93)) is True          # looked at once more: still there
    assert states(db, iid)["vinted"] == "failed" and db.listing(iid, "vinted")["url"] == f"{ADDRESS['vinted']}?item=1"
    assert said.ops == [f"⚠️ {TITLE} couldn't be deleted on Vinted for its fresh listing after 3 tries: RuntimeError: "
                        f"the tab went away. It stays as it is there: {ADDRESS['vinted']}?item=1"]
    assert turn(s, db, "vinted", NOW + timedelta(days=3)) is False and len(sites["vinted"].deletes) == 3


def test_a_delete_that_took_after_all_is_never_left_deleted_and_not_posted_again(s, db, sites, said):
    """Delete pressed, the site's own data still showing the listing a minute later (its data lags) — and gone at the
    next look: that was OUR delete; the row goes back in line. (A listing gone that the cycle never pressed Delete
    on is WO56's "gone from <Site>": never relisted.)"""
    s.data["relist_cycle"]["pause_after_failures"] = 99     # (the brake's own tests: test_wo71_brake.py)
    iid = up(db, on=("poshmark", "vinted"))
    rc.plan(s, db, NOW)
    sites["poshmark"].gone = {"gone": False, "error": "Delete pressed, but Poshmark's public page still shows the listing"}
    assert turn(s, db, "poshmark") is True and db.listing(iid, "poshmark")["status"] == "posted"
    sites["poshmark"].seen = {"state": "gone", "why": "Poshmark's page answers 404 (the photo check settles it)"}
    assert turn(s, db, "poshmark", NOW + timedelta(minutes=31)) is True
    assert states(db, iid)["poshmark"] == "deleted" and db.listing(iid, "poshmark")["status"] == "queued"
    assert len(sites["poshmark"].deletes) == 1 and len(events(db, "relist_delete_took")) == 1 and said.ops == []
    other = up(db, seq=2)                                   # … and one whose page then says neither gone nor for sale
    rc.start(s, db, other, NOW, NOW)
    sites["depop"].gone = {"gone": False, "error": "Delete listing pressed, but it is still there"}
    assert turn(s, db, "depop") is True
    sites["depop"].seen = {"state": "other", "why": "Depop shows it paused"}
    for _ in range(2):
        turn(s, db, "depop", NOW + timedelta(minutes=31))
    assert states(db, other)["depop"] == "failed" and len([d for d in sites["depop"].deletes if "item=2" in d[0]]) == 1
    assert [line for line in said.ops if "item=2" in line] == [
        f"⚠️ {TITLE}: Delete was pressed on Depop for its fresh listing, and its page now says neither gone nor for "
        f"sale (Depop shows it paused) — nothing more is done there: {ADDRESS['depop']}?item=2"]


def test_a_sale_that_arrives_right_before_the_delete_stops_it(s, db, sites, said, monkeypatch):
    """GET /tasks is asked once more right before the delete (as before a price's Save)."""
    from thrift_agent import sales
    iid = up(db)
    rc.plan(s, db, NOW)
    asked = []

    def tasks(db_, sites_, force=False):
        asked.append((tuple(sites_), force))
        db_.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, status, fetched_at) VALUES ('t_9', ?, "
                         "'poshmark', 'pending', ?)", (iid, iso(NOW)))
        return 1
    monkeypatch.setattr(sales, "fetch_tasks", tasks)
    assert turn(s, db, "depop") is True
    assert asked == [(("poshmark", "depop", "vinted"), True)] and sites["depop"].deletes == []
    assert set(states(db, iid).values()) == {"left"} and db.listing(iid, "depop")["status"] == "posted"


def test_a_site_whose_delete_shows_it_sold_stops_the_item(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    sites["depop"].gone = {"gone": False, "sold": True}     # Depop's page was SoldOut at the bin
    assert turn(s, db, "depop") is True and set(states(db, iid).values()) == {"left"}
    assert db.listing(iid, "depop")["status"] == "posted"   # the sale net records the sale, not the cycle


def test_nothing_runs_while_the_cycle_is_off_or_the_site_is_not_ready(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    s.data["relist_cycle"]["enabled"] = False
    assert turn(s, db, "poshmark") is False and sites["poshmark"].looks == []
    s.data["relist_cycle"]["enabled"] = True
    rc.record_practice(db, "poshmark", None)
    assert turn(s, db, "poshmark") is False and sites["poshmark"].looks == [] and states(db, iid)["poshmark"] == "due"


# ---------------------------------------------------------------- after: the new listing, the card, the day's line

def test_the_new_listing_live_closes_the_cycle_edits_the_card_and_restarts_the_clock(s, db, sites, said):
    iid = up(db, price=40, on=("poshmark", "depop"))
    change(db, iid, "poshmark", 40, 36, days_ago=20)
    change(db, iid, "depop", 40, 36, days_ago=20)
    db.set_item(iid, drop_stage=1, last_drop_at=iso(NOW - timedelta(days=20)))
    rc.plan(s, db, NOW)
    old = db.listing(iid, "poshmark")["url"]
    turn(s, db, "poshmark")
    turn(s, db, "depop")
    assert rc.follow(s, db, "poshmark") is False            # still on its way
    new = posted_again(db, iid, "poshmark", NOW + timedelta(minutes=9), price=40)
    assert turn(s, db, "poshmark", NOW + timedelta(minutes=10)) is True
    row = site_row(db, iid, "poshmark")
    assert (row["state"], row["old_url"], row["new_url"]) == ("relisted", old, new)
    assert said.cards == [iid] and cycle_state(db, iid) == "running" and db.item(iid)["drop_stage"] == 1
    assert rc.price_for(db, iid, "poshmark") is None        # the queue's own rules again
    assert rc.announce(s, db, NOW + timedelta(minutes=11)) is None       # Depop's is still on its way
    posted_again(db, iid, "depop", NOW + timedelta(minutes=20), price=40)
    assert rc.follow(s, db, "depop") is True and cycle_state(db, iid) == "done"
    it = db.item(iid)
    assert it["drop_stage"] == 0 and it["last_drop_at"] is None          # a new cycle: its own cut at its day 14
    assert events(db, "relist_done") == [{"cycle": 1, "sites": {"poshmark": "relisted", "depop": "relisted"}}]
    later = NOW + timedelta(minutes=30)
    assert pricedrop.plan(db, later) == [] and db.item(iid)["next_drop_at"] == iso(NOW + timedelta(days=14, minutes=20))
    assert pricedrop.relist_due(db, db.item(iid), now=later) == NOW + timedelta(days=30, minutes=20)
    assert rc.due(s, db, later) == [] and rc.plan(s, db, later) == []
    text = rc.announce(s, db, later)
    assert text == (f"♻️ Fresh listings today (her prices): {pricedrop.short_name(db, iid)} — Poshmark $40 · "
                    "Depop $40 (links on the cards).")
    assert said.group == [(text, True)] and rc.announce(s, db, later + timedelta(hours=3)) is None    # ONE a day, silent
    assert rc.beat(s, db, later) == {"today": 1, "day": "2026-11-20", "running": 0}


def test_an_ebay_delete_waits_until_ebays_own_reads_show_it_ended():
    """Live 2026-12-14 12:32 AM: for seconds after endListing answered ENDED, eBay's read by id and its SKU search still
    showed the listing ACTIVE — the queue took it for the new listing, ten times over for one item. The delete is gone
    once eBay's own data agrees (at most rs.EBAY_SETTLE_S; then endListing's own answer stands)."""
    import asyncio

    def live(status):
        return SimpleNamespace(listing_id="407360366246", status=status, for_sale=status == "ACTIVE")

    class Client:
        def __init__(self, lag):
            self.lag, self.reads = lag, 0

        async def read_one(self, lid):
            self.reads += 1
            return live("ACTIVE" if self.reads <= self.lag else "ENDED")

        async def by_sku(self, sku):
            return [live("ACTIVE" if self.reads <= self.lag else "ENDED")]

    class Poster:
        def __init__(self, lag):
            self.client = Client(lag)

        async def delist(self, url):
            return True

    listing = {"url": "https://www.ebay.com/itm/407360366246", "listing_id": "407360366246", "item_id": "i_x"}
    waits = []

    async def sleep(n):
        waits.append(n)
    p = Poster(lag=2)
    assert asyncio.run(rs.Ebay().delete(None, None, p, None, listing, {}, None, sleep=sleep)) == {"gone": True}
    assert p.client.reads == 3 and waits == [rs.EBAY_SETTLE_EVERY] * 2
    waits.clear()
    p = Poster(lag=10 ** 6)                                          # never caught up: endListing's ENDED stands
    assert asyncio.run(rs.Ebay().delete(None, None, p, None, listing, {}, None, sleep=sleep)) == {"gone": True}
    assert len(waits) == rs.EBAY_SETTLE_S // rs.EBAY_SETTLE_EVERY


def test_the_deleted_listing_recorded_as_the_new_one_goes_back_in_line(s, db, sites, said):
    """Live 2026-12-13 11:53 PM (the Vans on eBay): the old listing, ended, was found "live" by eBay's lagging search and
    recorded as the new one — the row would wait forever for another address and the brake trip at 2 hours. It goes
    back in line; the real new listing then closes it."""
    iid = up(db, on=("depop",))
    rc.plan(s, db, NOW)
    old = db.listing(iid, "depop")["url"]
    turn(s, db, "depop")
    assert db.listing(iid, "depop")["status"] == "queued"
    db.upsert_listing(iid, "depop", status="posted", url=old)             # the stale adoption
    assert rc.follow(s, db, "depop") is True
    row = db.listing(iid, "depop")
    assert row["status"] == "queued" and row["url"] is None and row["error"].startswith(rc.MARK)
    assert site_row(db, iid, "depop")["state"] == "deleted" and events(db, "relist_requeued")
    new = posted_again(db, iid, "depop", NOW + timedelta(minutes=20), price=40)
    assert rc.follow(s, db, "depop") is True and site_row(db, iid, "depop")["new_url"] == new


def test_a_new_listing_the_queue_gave_up_on_is_said_once(s, db, sites, said):
    iid = up(db, on=("depop",))
    rc.plan(s, db, NOW)
    turn(s, db, "depop")
    db.upsert_listing(iid, "depop", status="skipped", error="refused by Depop: the photos")
    assert rc.follow(s, db, "depop") is True and states(db, iid) == {"depop": "failed"} and cycle_state(db, iid) == "done"
    assert said.ops == [f"⚠️ {TITLE} was deleted on Depop for its fresh listing, but the new one didn't go up: posting "
                        "it again ended skipped: refused by Depop: the photos"]
    assert rc.follow(s, db, "depop") is False and db.item(iid)["drop_stage"] is None


def test_the_second_cycle_reads_only_the_present_listing(s, db, sites, said):
    """The deleted listing's cut and her hand prices on it say nothing about the new one: a hand cut undone at the
    first relist isn't named again; a raise of hers that was kept stays her price."""
    cut = up(db, seq=1, price=40, days=41, on=("poshmark",))
    change(db, cut, "poshmark", 35, 31, days_ago=20)
    raised = up(db, seq=2, price=35, on=("poshmark",))
    change(db, raised, "poshmark", 75, 67, days_ago=20)
    assert rc.plan(s, db, NOW) == [cut, raised]
    for n, (iid, price) in enumerate(((cut, 40), (raised, 75))):     # ONE item off a site at a time (the brake)
        assert turn(s, db, "poshmark", NOW + timedelta(minutes=10 * n)) is True
        assert rc.price_for(db, iid, "poshmark") == price
        posted_again(db, iid, "poshmark", NOW + timedelta(minutes=10 * n + 5), price=price)
        assert turn(s, db, "poshmark", NOW + timedelta(minutes=10 * n + 6)) is True        # its follow-up
    assert cycle_state(db, cut) == "done" and cycle_state(db, raised) == "done"
    got = own(db, cut, "poshmark")
    assert (got["price"], got["hand_cut"], got["hand_raise"]) == (40, False, False)
    assert own(db, raised, "poshmark")["price"] == 75 and not own(db, raised, "poshmark")["hand_raise"]
    change(db, raised, "poshmark", 75, 67, days_ago=-14)    # the new listing's own cut, at its day 14
    change(db, cut, "poshmark", 40, 36, days_ago=-14)
    assert own(db, raised, "poshmark")["price"] == 75 and own(db, cut, "poshmark")["price"] == 40
    assert not own(db, cut, "poshmark")["hand_cut"]
    db.set_item(raised, owner_price=60)                     # her newer word in Telegram: her price everywhere again
    change(db, raised, "poshmark", 67, 60, days_ago=-20, stage="owner")
    assert own(db, raised, "poshmark")["price"] == 60
    again = NOW + timedelta(days=31)
    assert sorted(i for i, _ in rc.due(s, db, again)) == sorted([cut, raised])
    assert rc.start(s, db, cut, again, again) == 2 and site_row(db, cut, "poshmark", 2)["price"] == 40


# ---------------------------------------------------------------- her words

def test_no_relist_keeps_an_item_out_and_calls_off_what_is_not_deleted_yet(s, db, sites, said):
    iid = up(db)
    rc.plan(s, db, NOW)
    turn(s, db, "poshmark")                                 # Poshmark's is deleted already: its new one still goes up
    assert rc.exclude(db, iid) == 2
    assert states(db, iid) == {"poshmark": "deleted", "depop": "left", "vinted": "left"}
    assert [turn(s, db, mp) for mp in ("depop", "vinted")] == [False, False] and sites["depop"].looks == []
    posted_again(db, iid, "poshmark")
    assert rc.follow(s, db, "poshmark") is True and cycle_state(db, iid) == "done"
    assert rc.due(s, db, NOW + timedelta(days=90)) == []
    for text, hit in (("no relist", True), ("No re-list.", True), ("no relists", True), ("norelist", True),
                      ("no drop", False), ("relist", False), ("no relist please ok", False)):
        assert bool(rc.NO_RELIST.match(text)) is hit and approve._no_relist_reply(text) is hit


def test_keep_her_lower_price_is_understood_and_a_cycle_under_way_follows(s, db, sites, said):
    for text, words in (("keep her lower price frame jeans", "frame jeans"), ("Keep my lower price: Polo", "Polo"),
                        ("keep lower prices — tote", "tote"), ("keep the lower price", "")):
        assert rc.KEEP_LOWER.match(text)[1] == words
    assert rc.KEEP_LOWER.match("keep it") is None
    iid = up(db, price=40)
    change(db, iid, "depop", 35, 31)
    rc.plan(s, db, NOW)
    assert site_row(db, iid, "depop")["price"] == 40
    assert rc.keep_lower(db, "Tory Burch") == (iid, TITLE, ["depop"])
    assert site_row(db, iid, "depop")["price"] == 35 and site_row(db, iid, "poshmark")["price"] == 40
    turn(s, db, "depop")
    assert rc.price_for(db, iid, "depop") == 35


# ---------------------------------------------------------------- the roll-out plan

def test_the_roll_out_plan_names_the_days_the_first_items_and_every_hand_price(s, db, sites, said):
    from thrift_agent.ebay import backfill
    plain = up(db, seq=1, price=30, days=50, on=("poshmark", "depop", "vinted", "ebay"), ebay=12)
    raised = up(db, seq=2, price=35, days=45)
    lowered = up(db, seq=3, price=40, days=40)
    up(db, seq=4, price=20, days=10)                        # not due
    db.kv_set(backfill.KEY, json.dumps({"items": {plain: {"n": 1, "queued_at": iso(NOW - timedelta(days=12))}}}))
    change(db, raised, "poshmark", 75, 67)
    change(db, lowered, "vinted", 35, 31)
    change(db, plain, "depop", 30, 27)
    s.data["relist_cycle"]["per_day"] = 2
    rc.record_practice(db, "vinted", None)
    plan = rc.rollout(s, db, NOW)
    assert (plan["due"], plan["per_day"], plan["days"]) == (3, 2, 2)
    assert plan["by_site"] == {"poshmark": 3, "depop": 3, "vinted": 3, "ebay": 0} and plan["young"]["ebay"] == 1
    assert [i["item"] for i in plan["first"]] == [plain, raised]
    assert plan["hand_cuts"] == [(lowered, TITLE, "vinted", 35.0, 31.0, 40)]
    assert plan["hand_raises"] == [(raised, TITLE, "poshmark", 67.0, 75)]
    assert plan["not_ready"] == {"vinted": "no practice run yet (its delete dialog isn't recorded)"}
    text = rc.rollout_text(plan)
    assert text.startswith("♻️ The 30-day relist — the plan before it is switched on. 3 items are over 30 days old and "
                           "unsold: Poshmark 3 · Depop 3 · Vinted 3 listings. At 2 items a day, oldest first, that "
                           "takes 2 days;")
    assert "go with each item's next cycle: 1 eBay listing." in text
    assert f"1. {TITLE} — Poshmark $30 · Depop $30 · Vinted $30\n2. {TITLE} — Poshmark $75 · Depop $35 · Vinted $35" in text
    assert f"• {TITLE} — Vinted: you set $35, $31 now → $40" in text
    assert f"A price you raised by hand is kept: {TITLE[:34]} (Poshmark $75)." in text
    assert "Vinted: no practice run yet (its delete dialog isn't recorded)." in text
    assert db.conn.execute("SELECT COUNT(*) FROM relist_cycles").fetchone()[0] == 0          # a plan starts nothing


# ---------------------------------------------------------------- the practice run

def test_a_practice_run_is_asked_for_made_on_an_overdue_listing_and_opens_the_gate(s, db, sites, said):
    iid = up(db)
    rc.record_practice(db, "depop", None)
    assert rc.ready(s, db, "depop") == "no practice run yet (its delete dialog isn't recorded)"

    def serve(site):
        return asyncio.run(rc.serve_practice(s, db, site, None, None, None, NOW))
    assert serve("depop") is False                          # nothing asked: nothing opened
    rc.request_practice(db, "depop")
    assert serve("depop") is True and sites["depop"].practices == [f"{ADDRESS['depop']}?item=1"]
    assert rc.ready(s, db, "depop") is None and rc.practices(db)["depop"]["window"] == WINDOW
    assert said.ops == [f"🧪 Depop's delete dialog on {TITLE}: buttons Cancel, Delete listing — Cancel pressed, "
                        "nothing deleted. Practice run passed."]
    assert serve("depop") is False and db.listing(iid, "depop")["status"] == "posted"         # asked once, made once
    rc.request_practice(db, "ebay")
    assert serve("ebay") is True and said.ops[-1] == "🧪 eBay needs no practice run: its listings are ended through its API."
    sites["vinted"].practised = {"ok": False, "why": "no dialog came up", "window": {}}
    rc.request_practice(db, "vinted")
    assert serve("vinted") is True and rc.ready(s, db, "vinted") == "its practice run didn't pass (no dialog came up)"
    assert said.ops[-1].endswith("Practice run NOT passed: no dialog came up.")
    sites["poshmark"].seen = {"state": "live", "ours": True, "busy": ["it is in a buyer's bundle"]}
    rc.request_practice(db, "poshmark")                     # never on a listing a buyer is in the middle of
    assert serve("poshmark") is True and sites["poshmark"].practices == []
    assert said.ops[-1] == ("🧪 Poshmark's practice run didn't start: no overdue listing of ours there is free for it "
                            "(it is in a buyer's bundle).")


def test_a_practice_run_that_deleted_the_listing_is_that_items_own_relist_and_is_said(s, db, sites, said):
    """A site whose Delete asks nothing: the practice run is only ever made on an item due for its relist."""
    iid = up(db)
    rc.record_practice(db, "depop", None)
    sites["depop"].practised = {"ok": False, "deleted": True, "why": "the listing was gone after the practice run",
                                "window": {}}
    rc.request_practice(db, "depop")
    assert asyncio.run(rc.serve_practice(s, db, "depop", None, None, None, NOW)) is True
    assert db.listing(iid, "depop")["status"] == "queued" and states(db, iid)["depop"] == "deleted"
    assert rc.ready(s, db, "depop") is not None             # … and nothing else is deleted there
    assert len(said.ops) == 1 and said.ops[0].startswith(f"⚠️ Depop's practice run on {TITLE} DELETED the listing")


# ---------------------------------------------------------------- what each site's own data says (relistsites)

def test_the_recorded_dialog_has_one_delete_button_and_a_cancel():
    assert rs.confirm_button(WINDOW) == "Delete listing"
    assert rs.confirm_button({"buttons": ["Cancel", "Delete", "Archive"]}) is None           # never a guess
    assert rs.confirm_button({"buttons": ["Cancel"]}) is None and rs.confirm_button(None) is None
    assert rs.practice_ok(WINDOW, True, True) == (True, None)
    assert rs.practice_ok({}, False, True) == (False, "no dialog came up")
    assert rs.practice_ok({"buttons": ["Delete"]}, True, True) == (False, "no cancel among its buttons (Delete)")
    assert rs.practice_ok(WINDOW, False, True) == (False, "Cancel didn't close the dialog")
    assert rs.practice_ok(WINDOW, True, False) == (False, "the listing isn't live after the practice run")
    assert rs.practice_ok({"buttons": ["Cancel", "Delete", "Yes"]}, True, True)[0] is False


def test_poshmarks_own_page_decides():
    page = {"title": "Tory Burch Red Ballet Flats, size 7.5", "inventory": {"status": "available"}, "creator_id": "me",
            "active_buyer_offer_count": 0, "comment_count": 0, "comments": []}
    assert rs.posh_look(page, TITLE, NOW) == {"state": "live", "ours": True, "busy": [], "reserved": [],
                                              "interest": [], "unknown": []}
    assert rs.posh_look({**page, "inventory": {"status": "sold_out"}}, TITLE, NOW) == {"state": "sold"}
    assert rs.posh_look({**page, "inventory": {"status": "not_for_sale"}}, TITLE, NOW)["state"] == "other"
    assert rs.posh_look({"gone": True}, TITLE, NOW)["state"] == "gone"
    assert rs.posh_look(None, TITLE, NOW) == {"state": "live", "ours": None, "busy": [], "reserved": [],
                                              "interest": [], "unknown": ["its page couldn't be read"]}
    assert rs.posh_look({**page, "inventory": {"status": "reserved"}}, TITLE, NOW)["reserved"] == [
        "Poshmark shows it reserved"]
    hers = rs.posh_look({**page, "title": "Tory Burch flats SALE"}, TITLE, NOW)
    assert hers["ours"] is False and hers["why"] == "its title there is “Tory Burch flats SALE”"
    assert rs.posh_look({**page, "active_buyer_offer_count": 2}, TITLE, NOW)["busy"] == ["2 open offers"]
    no_count = {k: v for k, v in page.items() if k != "active_buyer_offer_count"}
    assert rs.posh_look(no_count, TITLE, NOW)["unknown"] == ["its open offers aren't in Poshmark's data"]
    talk = [{"creator_id": "buyer", "created_at": iso(NOW - timedelta(days=2))},
            {"creator_id": "me", "created_at": iso(NOW - timedelta(hours=1))}]
    talked = rs.posh_look({**page, "comment_count": 2, "comments": talk}, TITLE, NOW)
    assert talked["busy"] == [] and talked["interest"][0].startswith("a buyer's comment")     # interest, no deal
    old = [{"creator_id": "buyer", "created_at": iso(NOW - timedelta(days=4))}]
    assert rs.posh_look({**page, "comment_count": 1, "comments": old}, TITLE, NOW)["interest"] == []
    assert rs.posh_look({**page, "comment_count": 3}, TITLE, NOW)["unknown"] == ["its comments aren't in Poshmark's data"]


def test_vinteds_own_data_decides():
    base = {"title": TITLE, "reserved": False, "hidden": False, "closed": False, "conversations": 0}
    assert rs.vinted_look(base, TITLE, NOW) == {"state": "live", "ours": True, "busy": [], "reserved": [],
                                                "interest": [], "unknown": []}
    assert rs.vinted_look({**base, "gone": True}, TITLE, NOW)["state"] == "gone"
    assert rs.vinted_look({**base, "closed": True}, TITLE, NOW) == {"state": "sold"}
    assert rs.vinted_look({**base, "hidden": True}, TITLE, NOW)["state"] == "other"
    assert rs.vinted_look({**base, "title": "Another shoe"}, TITLE, NOW)["ours"] is False
    assert rs.vinted_look({**base, "reserved": True}, TITLE, NOW)["reserved"] == ["it is reserved"]
    unread = rs.vinted_look({**base, "conversations": None, "inbox_error": "HTTP 403"}, TITLE, NOW)
    assert unread["unknown"] == ["its conversations couldn't be read (HTTP 403)"]
    recent = {**base, "conversations": 2, "offers": 1, "latest": iso(NOW - timedelta(days=1))}
    assert rs.vinted_look(recent, TITLE, NOW)["busy"][0].startswith("an offer in a conversation ")
    talk = {**base, "conversations": 1, "offers": 0, "latest": iso(NOW - timedelta(days=2))}
    assert rs.vinted_look(talk, TITLE, NOW)["busy"] == []
    assert rs.vinted_look(talk, TITLE, NOW)["interest"][0].startswith("a buyer's conversation ")
    stale = {**base, "conversations": 3, "offers": 2, "latest": iso(NOW - timedelta(days=20))}     # an offer weeks ago
    assert rs.vinted_look(stale, TITLE, NOW)["busy"] == []
    quiet = {**base, "conversations": 1, "offers": 0, "latest": iso(NOW - timedelta(days=9))}
    assert rs.vinted_look(quiet, TITLE, NOW)["busy"] == [] and rs.vinted_look(quiet, TITLE, NOW)["unknown"] == []
    undated = {**base, "conversations": 1, "offers": 0, "latest": None}
    assert rs.vinted_look(undated, TITLE, NOW)["unknown"] == ["when its last conversation was isn't in Vinted's data"]


def test_ebays_own_data_decides():
    live = SimpleNamespace(status="ACTIVE", sold=0, was_sold=False)
    ok = {"pending_offers": 0, "free": {"used": 120, "limit": 250}}
    assert rs.ebay_look(live, ok, TITLE, True, NOW) == {"state": "live", "ours": True, "busy": [], "reserved": [],
                                                        "interest": [], "unknown": [], "hold": []}
    assert rs.ebay_look(None, ok, TITLE, True, NOW)["state"] == "gone"
    assert rs.ebay_look(SimpleNamespace(status="ENDED", sold=1, was_sold=True), ok, TITLE, True, NOW) == {"state": "sold"}
    assert rs.ebay_look(SimpleNamespace(status="ENDED", sold=0, was_sold=False), ok, TITLE, True, NOW)["state"] == "other"
    assert rs.ebay_look(live, ok, TITLE, False, NOW)["ours"] is False
    assert rs.ebay_look(live, None, TITLE, True, NOW)["unknown"] == ["thrift-api didn't answer about its offers"]
    offers = rs.ebay_look(live, {**ok, "pending_offers": 1}, TITLE, True, NOW)
    assert offers["busy"] == ["1 Best Offer pending"]
    unread = rs.ebay_look(live, {"pending_offers": None, "offers_error": "HTTP 500", "free": ok["free"]}, TITLE, True, NOW)
    assert unread["unknown"] == ["its Best Offers couldn't be read (HTTP 500)"]
    full = rs.ebay_look(live, {"pending_offers": 0, "free": {"used": 250, "limit": 250}}, TITLE, True, NOW)
    assert full["hold"] == ["this month's 250 free listings are used up — a new one would cost its fee"]
    assert full["busy"] == []
    assert (full["until"].month, full["until"].day) == (12, 1)                        # looked at again next month
    uncounted = rs.ebay_look(live, {"pending_offers": 0, "free": {"used": None, "limit": 250, "error": "x"}}, TITLE, True, NOW)
    assert uncounted["unknown"] == ["this month's eBay listings couldn't be counted (x)"]


# ---------------------------------------------------------------- the queue posts the new listing at her own price

def test_the_queue_posts_the_new_listing_at_her_own_price_on_each_site(s, db, sites, said):
    """The normal queue takes the row put back in line (Poshmark: the item `ready` again) — with HER price on that
    site, never the card's when she had raised it there, and only between the delete and the new listing."""
    from thrift_agent.post import runner
    iid = up(db, price=85, on=("poshmark", "depop"))        # the card's price ($85: the render's own)
    change(db, iid, "poshmark", 120, 108)                   # she had raised Poshmark's to $120 by hand
    change(db, iid, "depop", 85, 76)
    assert runner.next_job(s, db, ["poshmark"], False) is None           # live: nothing to post
    rc.plan(s, db, NOW)
    turn(s, db, "poshmark")
    turn(s, db, "depop")
    job = runner.next_job(s, db, ["poshmark"], False)
    assert job is not None and (job[0], job[1], job[3]) == (iid, "poshmark", "publish")
    assert job[2].price == 120 and job[2].title == TITLE
    assert runner.cross_render_of(db, iid, "depop").price == 85          # the agent's cut is gone: her price
    posted_again(db, iid, "poshmark", price=120)
    posted_again(db, iid, "depop", price=85)
    turn(s, db, "poshmark")
    turn(s, db, "depop")
    assert cycle_state(db, iid) == "done" and runner.next_job(s, db, ["poshmark"], False) is None
    assert rc.price_for(db, iid, "poshmark") is None and rc.price_for(db, iid, "depop") is None


def test_a_relist_whose_render_carries_an_older_price_still_goes_up_at_her_price(s, db, sites, said):
    """Live 2026-11-27: four Poshmark relists (Solid & Striped: the render's $45, her price $140) waited 1.5 h after
    their deletes — the queue's approval asked the render's price to be hers. A relist's price is her own, worked out
    by the cycle: her approved price is the approval."""
    from thrift_agent.post import runner
    iid = up(db, price=140, on=("poshmark",))
    renders = loads(db.item(iid)["renders"])
    renders["poshmark"]["price"] = 45                         # an older price left on the render
    db.set_item(iid, renders=renders)
    assert runner.next_job(s, db, ["poshmark"], False) is None
    rc.plan(s, db, NOW)
    turn(s, db, "poshmark")
    job = runner.next_job(s, db, ["poshmark"], False)
    assert job is not None and job[0] == iid and job[2].price == 140
    db.set_item(iid, owner_price=None)                        # never without her price
    assert runner.next_job(s, db, ["poshmark"], False) is None


def test_depops_listing_is_ours_by_the_sku_on_its_manage_page():
    """Live 2026-11-27: nine of the 98 Depop addresses aren't made of the title's words (the brand first, "&" as
    "amp", a title reworded since) — the SKU on /manage/ decides; the address only for a listing that shows none."""
    iid, url = "i_261020_599a06", "https://www.depop.com/products/tetianrsorokina-mng-mango-mango-satin-button-down-52c7/"
    title = "Mango Satin Button-Down Blouse Camel Brown Patch Pocket size M"
    assert rs.depop_ours(iid, [iid], url, [title]) == {"ours": True}
    assert rs.depop_ours(iid, [f"{iid}-r2"], url, [title]) == {"ours": True}           # one posted again before
    assert rs.depop_ours(iid, ["i_261020_000000"], url, [title]) == {
        "ours": False, "why": "its SKU there is i_261020_000000, not this item's"}
    assert rs.depop_ours(iid, None, url, [title]) == {"ours": None}                    # unread: never "ours"
    plain = "https://www.depop.com/products/shop-levis-501-cutoff-shorts-1a2b/"
    assert rs.depop_ours(iid, [], plain, ["Levi's 501 Cutoff Shorts"]) == {"ours": True}        # from before the SKU
    assert rs.depop_ours(iid, [], plain, [title, ""]) == {
        "ours": False, "why": "it shows no SKU and its address isn't our title's"}


class DepopPoster:
    def __init__(self, state="live", skus=(True, ["i_1"])):
        self.state, self.skus = state, skus

    def listing_address(self, url):
        return url

    async def depop_state(self, url):
        return self.state

    async def _sku_on(self, address, sku):
        return self.skus


def test_depops_look_reads_its_page_its_sku_and_never_takes_unread_for_none():
    listing = {"url": "https://www.depop.com/products/shop-some-thing-1a2b/", "item_id": "i_1", "fields_json": "{}"}

    def look(poster):
        return asyncio.run(rs.Depop().look(None, None, poster, None, listing, "Another Title", NOW))
    got = look(DepopPoster())
    assert (got["state"], got["ours"], got["busy"]) == ("live", True, [])
    assert got["unknown"] == ["its offers and messages can't be read"]                 # no reader recorded yet
    assert look(DepopPoster(state="sold")) == {"state": "sold"} and look(DepopPoster(state="gone"))["state"] == "gone"
    other = look(DepopPoster(skus=(False, ["i_9"])))
    assert other["ours"] is False and other["why"] == "its SKU there is i_9, not this item's"
    unread = look(DepopPoster(skus=(None, [])))
    assert unread["ours"] is True and "its SKU on Depop's manage page couldn't be read" in unread["unknown"]

    class Reader(DepopPoster):
        async def depop_interest(self, url, product_id=None, now=None):
            return self.interest
    reader = Reader()
    reader.interest = {"offers": 1, "messages": 2, "latest": iso(NOW - timedelta(days=1))}
    got = look(reader)
    assert got["busy"] == ["1 open offer"] and got["interest"][0].startswith("a buyer's message")
    reader.interest = {"offers": 0, "messages": 0, "latest": None}
    assert look(reader) == {"state": "live", "ours": True, "busy": [], "reserved": [], "interest": [], "unknown": []}
    reader.interest = {"offers": None, "messages": None, "error": "HTTP 401"}
    assert look(reader)["unknown"] == ["its offers couldn't be read (HTTP 401)", "its messages couldn't be read"]


def test_vinteds_title_may_be_the_one_its_own_form_was_given():
    info = {"title": "Zara Top White", "conversations": 0}
    assert rs.vinted_look(info, ["ZARA TOP WHITE!!", "Zara Top White"], NOW)["ours"] is True
    assert rs.vinted_look(info, ["Another", None], NOW)["ours"] is False


def test_a_relist_being_verified_is_looked_for_at_her_price_there(s, db, sites, said):
    """An unconfirmed publish of the new listing (WO53's verifying) and the reconciler look for OUR title at OUR
    price: for a relist that is her own price on Poshmark, not the card's."""
    from thrift_agent import reconcile
    from thrift_agent.post import runner
    iid = up(db, price=85, on=("poshmark",))
    change(db, iid, "poshmark", 120, 108)
    assert runner._render_for(db, iid, "poshmark").price == 85
    rc.plan(s, db, NOW)
    turn(s, db, "poshmark")
    assert runner._render_for(db, iid, "poshmark").price == 120
    assert [o["price"] for o in reconcile._ours(db) if o["id"] == iid] == [120]
    posted_again(db, iid, "poshmark", price=120)
    turn(s, db, "poshmark")
    assert runner._render_for(db, iid, "poshmark").price == 85 and reconcile._ours(db)[0]["price"] == 85


def test_doctor_says_the_switch_who_is_due_and_what_is_not_ready(s, db, sites, said):
    from thrift_agent import doctor
    up(db, seq=1)
    up(db, seq=2, days=10)
    assert rc.doctor_lines(s, db, NOW) == ["♻️ 30-day relist: on · 1 item due · 0 under way"]
    s.data["relist_cycle"].update(enabled=True, start="2026-11-28T14:00:00-05:00")
    rc.record_practice(db, "vinted", None)
    assert rc.doctor_lines(s, db, NOW) == [
        "♻️ 30-day relist: on from 2026-11-28T14:00:00-05:00 · 1 item due · 0 under way",
        "  not ready (its listings wait until its delete is practised; the other sites go ahead): Vinted — no "
        "practice run yet (its delete dialog isn't recorded)"]
    s.data["relist_cycle"]["enabled"] = False
    assert rc.doctor_lines(s, db, NOW)[0].startswith("♻️ 30-day relist: off · 1 item due")
    assert any(line.startswith("♻️ 30-day relist: off") for line in doctor.report(s, db))



def test_the_day_14_cut_waits_for_the_cycles_switch(s, db, sites, said):
    """Installing the code changes no price: on 2026-11-27 the new schedule would have cut 28 items (14–29 days old)
    at once. The dates are kept; the cut starts with the cycle's switch — or by itself with `price_drop.alone`; her
    own `thrift price-drop --now` is hers whatever the switch says."""
    iid = up(db, days=20)
    other = up(db, seq=2, days=21)
    s.data["relist_cycle"].update(enabled=True, start="2026-11-21T14:00:00-05:00")
    assert rc.cuts_on(s, NOW) is False and rc.cuts_on(None) is True
    assert pricedrop.plan(db, NOW, hold=not rc.cuts_on(s, NOW)) == []
    assert db.item(iid)["next_drop_at"] == iso(NOW - timedelta(days=6)) and (db.item(iid)["drop_stage"] or 0) == 0
    assert db.conn.execute("SELECT COUNT(*) FROM price_changes").fetchone()[0] == 0
    assert pricedrop.plan(db, NOW, item=other, force=True, hold=True) == [f"{other}:auto_1"]           # her --now
    at = NOW + timedelta(days=1, hours=4, minutes=1)        # 2:01 PM New York, the start's day
    assert rc.cuts_on(s, at) is True and pricedrop.plan(db, at, hold=not rc.cuts_on(s, at)) == [f"{iid}:auto_1"]
    s.data["relist_cycle"]["enabled"] = False
    assert rc.cuts_on(s, at) is False
    s.data["price_drop"] = {"alone": True}
    assert rc.cuts_on(s, at) is True


def test_a_price_kept_for_her_by_its_item_is_named_in_the_plan_with_its_question(s, db, sites, said):
    """Alex, 2026-11-27: the Polo tee ($6 on Vinted, card $85) and the biker shorts ($15 on Poshmark, card $95) keep
    her lower price until she says whether those were corrections of the card price."""
    tee = up(db, seq=1, price=85)
    change(db, tee, "vinted", 6, 5)
    plain = up(db, seq=2, price=40)
    assert rc.keep_item(db, plain) == [] and rc.kept_lower(db) == {}                  # nothing she lowered: nothing kept
    assert rc.keep_item(db, tee) == ["vinted"] and rc.kept_lower(db) == {tee: ["vinted"]}
    with pytest.raises(ValueError):
        rc.keep_item(db, "i_000000_000000")
    plan = rc.rollout(s, db, NOW)
    assert plan["kept"] == [(tee, TITLE, "vinted", 6, 85)] and plan["hand_cuts"] == []
    text = rc.rollout_text(plan)
    assert "Were they corrections? Reply “price <amount>” to the item's card" in text
    assert f"• {TITLE} — Vinted $6 (the card says $85)" in text
    rc.plan(s, db, NOW)
    assert site_row(db, tee, "vinted")["price"] == 6 and site_row(db, tee, "poshmark")["price"] == 85


def test_a_reader_is_recorded_only_when_it_read_every_listing_in_full(s, db, sites, said):
    """`thrift relist-cycle --check-reader <site>`: the site's look on up to 3 live listings of ours, read only — the
    gate's reader part opens only when every one came back live, ours, with nothing it couldn't read."""
    from thrift_agent import relistsites
    monkey = sites["depop"]
    monkey.cannot_read = None
    for n in (1, 2, 3, 4):
        up(db, seq=n, days=30 + n)

    def check(site="depop"):
        return asyncio.run(rc.serve_reader_check(s, db, site, None, None, NOW))
    assert check() is False                                 # nothing asked
    monkey.seen = {"state": "live", "ours": True, "busy": [], "unknown": ["its offers couldn't be read (HTTP 401)"]}
    rc.request_reader_check(db, "depop")
    assert check() is True and relistsites.recorded(db, "depop") is None
    assert said.ops[-1] == ("🧪 Depop's buyers' interest couldn't be read in full (its offers couldn't be read (HTTP "
                            "401)) — nothing recorded; no listing is deleted there until it can.")
    assert len(monkey.looks) == 3 and monkey.deletes == []  # three listings read, nothing pressed
    assert monkey.looks[0].endswith("?item=4")              # the longest overdue first
    monkey.seen = {"state": "live", "ours": True, "busy": ["1 open offer"], "unknown": []}
    rc.request_reader_check(db, "depop")
    assert check() is True and relistsites.recorded(db, "depop")["listings"] == 3
    assert said.ops[-1].startswith("🧪 Depop's buyers' interest read on 3 live listings of ours — every one read in "
                                   "full (3 with a buyer in the middle). Recorded")
    assert check() is False                                 # asked once, made once
    assert rc.reader_proven([]) == (False, "no live listing of ours there to read")
    assert rc.reader_proven([{"state": "live", "ours": False, "why": "its SKU there is i_9"}]) == (False, "its SKU there is i_9")
    assert rc.reader_proven([{"error": "PosterError: tab closed"}]) == (False, "PosterError: tab closed")


# ---------------------------------------------------------------- Depop's offers and conversations (relistsites)

def depop_answers(n_talks=4, cut=False, has_more=False, mine_at=None, unread=0, offers=(1018358593,)):
    """Depop's two answers as the page job hands them over (recorded live 2026-11-27, after the page's scrub)."""
    ts = lambda days: int((NOW - timedelta(days=days)).timestamp())   # noqa: E731
    talks = [{"conversation_id": "<str>", "user_id": "<scrubbed>", "last_message_text": "<scrubbed>",
              "unread_count": 0, "last_message_timestamp": ts(1 + n), "last_read_timestamp": ts(1 + n),
              "product": {"id": 900000000 + n, "user_id": "<scrubbed>"}} for n in range(n_talks)]
    talks.insert(0, {"conversation_id": "<str>", "read_only": True, "chat_meta_status": "DEPOP_OFFICIAL",
                     "last_message_timestamp": ts(0), "product": {"id": 991946434}})
    if mine_at is not None:
        talks.append({"conversation_id": "<str>", "unread_count": unread, "last_message_timestamp": ts(mine_at),
                      "product": {"id": 991946434}})
    if cut:
        talks.append("<6 more>")
    return ({"objects": [{"product_id": p, "offer_count": "2", "picture_data": "<scrubbed>"} for p in offers],
             "page_info": {"has_more": False}},
            {"objects": talks, "page_info": {"has_more": has_more}})


def test_depops_offers_and_conversations_say_whether_a_buyer_is_in_the_middle():
    offers, talks = depop_answers()
    assert rs.depop_interest_of(offers, talks, 1018358593, NOW) == {"offers": 2, "messages": 0, "latest": None,
                                                                    "error": None}
    quiet = rs.depop_interest_of(offers, talks, 991946434, NOW)
    assert (quiet["offers"], quiet["messages"]) == (0, 0)    # Depop's own official chat about it is no buyer
    offers, talks = depop_answers(mine_at=1.5, unread=1)
    got = rs.depop_interest_of(offers, talks, 991946434, NOW)
    assert got["messages"] == 1 and got["unread"] is True and rs._when(got["latest"]) == NOW - timedelta(days=1.5)
    assert rs.depop_interest_of(offers, talks, None, NOW)["error"] == "its Depop product number isn't in the shop's list"
    assert rs.depop_interest_of(None, talks, 991946434, NOW)["offers"] is None
    assert rs.depop_interest_of({"objects": ["<9 more>"]}, talks, 1, NOW)["error"] == \
        "Depop's offers weren't read to their end"
    # a list cut short still tells about the last 3 days when its oldest kept one is older; else it can't tell
    offers, talks = depop_answers(n_talks=11, cut=True)
    assert rs.depop_interest_of(offers, talks, 991946434, NOW)["messages"] == 0
    offers, talks = depop_answers(n_talks=2, cut=True)
    assert rs.depop_interest_of(offers, talks, 991946434, NOW)["messages"] is None
    assert rs._epoch(1794935108) == rs._epoch(1794935108000) and rs._epoch(None) is None


def test_depops_product_number_comes_from_the_shop_list():
    shop = {"listings": [{"id": "991946434", "slug": "tetianasorokina-zara-top-1a2b",
                          "url": "https://www.depop.com/products/tetianasorokina-zara-top-1a2b/"}]}
    assert rs.depop_product_id(shop, "https://www.depop.com/products/tetianasorokina-zara-top-1a2b/") == 991946434
    assert rs.depop_product_id(shop, "https://www.depop.com/products/tetianasorokina-other-9z9z/") is None
    assert rs.depop_product_id(None, "https://www.depop.com/products/x-y/") is None


def test_the_drivers_depop_read_is_one_page_job_for_ten_minutes(monkeypatch):
    from thrift_agent import orders
    from thrift_agent.post.ext_driver import ExtensionPoster
    offers, talks = depop_answers(mine_at=2)
    jobs = []

    async def probe(poster, url, known=None, candidates=None, **kw):
        jobs.append((url, tuple(candidates or [])))
        return {"event": "result", "candidates": [{"url": "webapi.depop.com/presentation/api/v1/offers/me/products/",
                                                   "http": 200, "json": offers},
                                                  {"url": "webapi.depop.com/presentation/api/v1/conversations/?limit=24"
                                                          "&unreadOnly=false", "http": 200, "json": talks}]}
    monkeypatch.setattr(orders, "probe_extension", probe)
    poster = ExtensionPoster.__new__(ExtensionPoster)
    poster.name, poster.site = "depop", "Depop"
    got = asyncio.run(poster.depop_interest("https://www.depop.com/products/x-y/", 991946434, NOW))
    again = asyncio.run(poster.depop_interest("https://www.depop.com/products/x-z/", 1018358593, NOW))
    assert (got["messages"], got["offers"], again["offers"]) == (1, 0, 2)
    assert jobs == [(rs.DEPOP_PAGE, (rs.DEPOP_OFFERS, rs.DEPOP_TALKS))]                # one job for both looks


def test_the_days_line_waits_for_the_days_items_until_half_past_nine(s, db, sites, said, monkeypatch):
    """Live 2026-11-27: past 8 PM the line went at once, with the one item done by then."""
    from datetime import datetime, timezone
    a = up(db, seq=1, on=("poshmark", "depop"))
    evening = datetime(2026, 11, 21, 1, 0, tzinfo=timezone.utc)          # 8:00 PM New York, Nov 20
    monkeypatch.setattr(rc, "_now", lambda: evening)                     # the records' own stamps that evening
    rc.plan(s, db, evening)
    asyncio.run(rc.run_one(s, db, "poshmark", None, None, None, evening))
    posted_again(db, a, "poshmark", evening, price=40)
    asyncio.run(rc.run_one(s, db, "poshmark", None, None, None, evening))   # Poshmark's new listing: relisted
    assert site_row(db, a, "poshmark")["state"] == "relisted"
    late = datetime(2026, 11, 21, 2, 10, tzinfo=timezone.utc)             # 9:10 PM: Depop still to do
    assert rc.announce(s, db, late) is None and said.group == []
    asyncio.run(rc.run_one(s, db, "depop", None, None, None, late))
    posted_again(db, a, "depop", late, price=40)
    assert rc.follow(s, db, "depop") is True
    text = rc.announce(s, db, late)                                      # settled: it goes at once, with both
    assert text and "Poshmark $40 · Depop $40" in text and len(said.group) == 1
    b = up(db, seq=2, on=("poshmark",))                                  # another day: one stuck past 9:30 PM
    nxt = evening + timedelta(days=1)
    monkeypatch.setattr(rc, "_now", lambda: nxt)
    rc.plan(s, db, nxt)
    asyncio.run(rc.run_one(s, db, "poshmark", None, None, None, nxt))
    posted_again(db, b, "poshmark", nxt, price=40)
    asyncio.run(rc.run_one(s, db, "poshmark", None, None, None, nxt))
    c = up(db, seq=3, days=45, on=("depop",))
    rc.start(s, db, c, nxt, nxt)                                         # started that day, never settles
    assert rc.announce(s, db, nxt + timedelta(hours=1, minutes=20)) is None          # 9:20 PM: waits
    assert rc.announce(s, db, nxt + timedelta(hours=1, minutes=31)) is not None      # 9:31 PM: goes all the same

