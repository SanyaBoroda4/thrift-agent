"""WO71 — the price-drop schedule of the 30-day cycle (the owner, 2026-11-27; it replaces WO41's 30 days, then 30
more): ONE 10% cut on every site 14 days after the item is live on all of them, never a second; at day 30 the item is
due for its relist (`pricedrop.relist_due` — the relist itself is relistcycle's, not tested here); listed again, the
cycle starts over: a cut 14 days after the new listings, a new relist date. An item already past day 30 with no cut
gets none (the roll-out). Her 'no drop' stops the cut, never the relist. WO41's `auto_2` rows stay as they are and
are never made again. The sites are test_wo41's stand-ins: nothing reaches a real one."""
import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from test_crosslist_flow import TITLE, _settings
from test_wo41 import NOW, URLS, Site, drop_all, iso, live, rows

from thrift_agent import notify, pricedrop
from thrift_agent.db import DB


@pytest.fixture
def said(monkeypatch):
    out = SimpleNamespace(group=[], ops=[])
    monkeypatch.setattr(notify, "group", out.group.append)
    monkeypatch.setattr(notify, "say", out.ops.append)
    return out


@pytest.fixture
def s(tmp_path):
    return _settings(tmp_path)


@pytest.fixture
def db(s):
    return DB(s.path("db"))


@pytest.fixture(autouse=True)
def _clock_at_now(monkeypatch):
    """pricedrop's own clock at the tests' NOW; `at` moves it on."""
    monkeypatch.setattr(pricedrop, "_now", lambda: NOW)


@pytest.fixture
def at(monkeypatch):
    """`at(21)`: the moment 21 days after NOW, pricedrop's own clock moved there."""
    def move(days: float):
        when = NOW + timedelta(days=days)
        monkeypatch.setattr(pricedrop, "_now", lambda: when)
        return when
    return move


def day(n: float):
    return NOW + timedelta(days=n)


def turn(s, db, sites, when) -> list[str]:
    """The poster's housekeeping and its site workers at `when`: the plan, then every due cut made."""
    started = pricedrop.plan(db, when)
    drop_all(s, db, sites, when)
    return started


def snapshot(db) -> list[dict]:
    return [dict(r) for r in db.conn.execute("SELECT * FROM price_changes ORDER BY id").fetchall()]


def events(db, kind: str) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM events WHERE kind=?", (kind,)).fetchone()[0]


def relist(db, iid, sites, when, price) -> None:
    """What the 30-day relist leaves behind: every site's listing deleted and posted again as a NEW listing at her own
    price — a new address, a new posted_at."""
    for mp, site in sites.items():
        db.upsert_listing(iid, mp, status="posted", posted_at=iso(when), url=f"{URLS[mp]}?listed={when:%m%d}",
                          price=price, price_live=None)
        site.price = price


def old_cut(db, iid, site, stage, made, status="done", old=40.0, new=36.0, retry=None) -> None:
    """A WO41 row as the live database holds it (its id without a cycle's stamp)."""
    db.conn.execute("INSERT INTO price_changes (id, item_id, marketplace, stage, old_price, new_price, pct, status, "
                    "due_at, retry_at, done_at, announced_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"pc_{iid}_{site}_{stage}", iid, site, stage, old, new, 10.0, status, iso(made), retry,
                     iso(made) if status == "done" else None, iso(made) if status == "done" else None, iso(made),
                     iso(made)))


# ---------------------------------------------------------------- day 14: the one cut

def test_day_13_nothing_day_14_one_cut_on_every_live_site_never_a_second(s, db, said, at):
    iid = live(db, {"poshmark": NOW, "depop": NOW, "vinted": NOW}, price=40)
    sites = {"poshmark": Site(40), "depop": Site(40), "vinted": Site(40)}
    assert turn(s, db, sites, at(13)) == [] and rows(db, iid) == {}                 # day 13: not yet
    assert db.item(iid)["next_drop_at"] == iso(day(14))
    assert turn(s, db, sites, at(14)) == [f"{iid}:auto_1"]                          # day 14: the cut
    assert {mp: site.price for mp, site in sites.items()} == dict.fromkeys(sites, 36)   # 10% off, on every site
    assert {key: r["status"] for key, r in rows(db, iid).items()} == {(mp, "auto_1"): "done" for mp in sites}
    assert all(r["due_at"] == iso(day(14)) for r in rows(db, iid).values())
    it = db.item(iid)
    assert it["drop_stage"] == 1 and it["next_drop_at"] is None and it["last_drop_at"] == iso(day(14))
    before = snapshot(db)
    for n in (15, 28, 30, 44, 60, 90):                                               # … and never a second
        assert turn(s, db, sites, at(n)) == []
        assert pricedrop.plan(db, day(n), item=iid, force=True) == []                # not even `--now`
    assert snapshot(db) == before and [site.saves for site in sites.values()] == [1, 1, 1]
    assert db.item(iid)["drop_stage"] == 1 and events(db, "price_drop_clock") == 0


@pytest.mark.parametrize("days,cut", [(13.9, False), (14, True), (29.9, True), (30, False), (31, False), (75, False)])
def test_an_item_already_past_day_30_with_no_cut_gets_none(db, days, cut):
    """The roll-out: most live items were more than 30 days past their clock. Their relist is what is due — a cut
    hours before a new listing at her full price would be pointless."""
    iid = live(db, {"poshmark": NOW - timedelta(days=days), "depop": NOW - timedelta(days=days)})
    assert pricedrop.plan(db, NOW) == ([f"{iid}:auto_1"] if cut else [])
    it = db.item(iid)
    assert len(rows(db, iid)) == (2 if cut else 0) and int(it["drop_stage"] or 0) == (1 if cut else 0)
    assert it["next_drop_at"] == (iso(day(14 - days)) if days < 14 else None)       # no cut to come past day 30
    assert pricedrop.relist_due(db, it, now=NOW) == day(30 - days)                   # the relist's own date
    if days >= 30:
        assert [pricedrop.plan(db, day(n)) for n in (1, 20, 200)] == [[], [], []] and rows(db, iid) == {}


def test_the_owners_now_makes_the_cut_whatever_the_day_once(s, db, said, at):
    """`thrift price-drop --now <item>`: her own command — before day 14, and for a listing past day 30 too."""
    early = live(db, {"poshmark": NOW - timedelta(days=2)}, seq=1, price=40)
    late = live(db, {"poshmark": NOW - timedelta(days=45)}, seq=2, price=40)
    assert pricedrop.plan(db, NOW) == []
    assert pricedrop.plan(db, NOW, item=early, force=True) == [f"{early}:auto_1"]
    assert pricedrop.plan(db, NOW, item=late, force=True) == [f"{late}:auto_1"]
    assert pricedrop.plan(db, NOW, item=early, force=True) == [] and pricedrop.plan(db, NOW, item=late, force=True) == []
    assert len(snapshot(db)) == 2 and [db.item(i)["drop_stage"] for i in (early, late)] == [1, 1]
    assert pricedrop.plan(db, day(12)) == [] and len(snapshot(db)) == 2             # day 14 of `early`: made already


def test_a_plan_beside_this_one_never_makes_the_cut_twice(db, monkeypatch):
    """`thrift price-drop --list` plans too, beside the poster: the cut is taken in one statement on the item."""
    iid = live(db, {"poshmark": NOW - timedelta(days=15)})
    real = pricedrop.why_not

    def meanwhile(db_, it, rows_=None):                    # the other plan got there between our read and our write
        db_.set_item(iid, drop_stage=1)
        return real(db_, it, rows_)
    monkeypatch.setattr(pricedrop, "why_not", meanwhile)
    assert pricedrop.plan(db, NOW) == [] and rows(db, iid) == {}


# ---------------------------------------------------------------- day 30: the relist's date

def test_relist_due_is_the_clock_plus_30_days_and_writes_nothing(db):
    iid = live(db, {"poshmark": NOW - timedelta(days=9), "depop": NOW - timedelta(days=5),
                    "vinted": NOW - timedelta(days=2)})
    it = db.item(iid)
    assert pricedrop.relist_due(db, it, now=NOW) == day(28)                          # the last site live + 30 days
    assert pricedrop.relist_due(db, it, db.listings_for(iid), NOW) == day(28)
    assert pricedrop.relist_due(db, it, now=day(100)) == day(28)                     # a date, due or not
    assert pricedrop.relist_due(db, None) is None
    assert dict(db.item(iid)) == dict(it)                                            # nothing written


def test_relist_due_with_a_site_that_never_went_live_counts_from_7_days_after_the_first(db):
    iid = live(db, {"poshmark": NOW - timedelta(days=5), "depop": NOW - timedelta(days=4), "vinted": None})
    assert pricedrop.relist_due(db, db.item(iid), now=NOW) is None                   # no clock yet
    assert pricedrop.relist_due(db, db.item(iid), now=day(2)) == day(32)             # the first + 7 days, + 30


@pytest.mark.parametrize("how,due", [("sold", False), ("takedown", False), ("delisted", False), ("not posted", False),
                                     ("no drop", True), ("gone", True)])
def test_relist_due_is_none_for_a_sold_or_taken_down_item_and_still_set_for_no_drop(db, how, due):
    iid = live(db, {"poshmark": NOW - timedelta(days=20), "depop": NOW - timedelta(days=20)})
    if how == "sold":
        db.upsert_listing(iid, "depop", status="sold")
    elif how == "takedown":
        db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, status, fetched_at) VALUES "
                        "('t_1', ?, 'depop', 'pending', ?)", (iid, iso(NOW)))
    elif how == "delisted":
        db.upsert_listing(iid, "poshmark", status="delisted")                        # Not For Sale / Hidden
    elif how == "not posted":
        db.set_item(iid, status="ready")
    elif how == "no drop":
        pricedrop.exclude(db, iid)
    else:                                                                            # WO56: merely gone from one site
        db.upsert_listing(iid, "depop", status="delisted", error="gone from Depop (its own data: 404) — not relisted")
    it = db.item(iid)
    assert pricedrop.relist_due(db, it, now=NOW) == (day(10) if due else None)
    assert (pricedrop.not_for_sale(db, it) is None) is due
    if how == "no drop":                                   # her 'no drop' is the cut's alone
        assert pricedrop.why_not(db, it) == "the owner said no drop"
        assert [pricedrop.plan(db, day(n)) for n in (0, 5, 9)] == [[], [], []] and rows(db, iid) == {}
        assert db.item(iid)["next_drop_at"] is None and pricedrop.relist_due(db, db.item(iid), now=day(9)) == day(10)


# ---------------------------------------------------------------- listed again: the cycle starts over

def test_the_cycle_repeats_from_the_new_listing(s, db, said, at):
    iid = live(db, {"poshmark": NOW, "depop": NOW}, price=40)
    sites = {"poshmark": Site(40), "depop": Site(40)}
    assert turn(s, db, sites, at(14)) == [f"{iid}:auto_1"] and sites["poshmark"].price == 36
    assert pricedrop.relist_due(db, db.item(iid), now=at(29)) == day(30)
    relist(db, iid, sites, at(30), 40)                     # day 30: deleted everywhere, listed again at her price
    assert turn(s, db, sites, at(30)) == []
    it = db.item(iid)
    assert it["drop_stage"] == 0 and it["last_drop_at"] is None                      # posted after the cut: a new cycle
    assert it["all_live_at"] == iso(day(30)) and it["next_drop_at"] == iso(day(44))  # the new listings' own clock
    assert pricedrop.relist_due(db, it, now=day(31)) == day(60)
    assert turn(s, db, sites, at(43)) == [] and sites["poshmark"].price == 40
    assert turn(s, db, sites, at(44)) == [f"{iid}:auto_1"]                           # 14 days after the new listings
    assert [site.price for site in sites.values()] == [36, 36] and [site.saves for site in sites.values()] == [2, 2]
    for n in (45, 52, 59):                                 # the new cycle's own cut is no relist: nothing more
        assert turn(s, db, sites, at(n)) == [] and db.item(iid)["drop_stage"] == 1
    assert events(db, "price_drop_clock") == 1 and events(db, "price_drop_due") == 2
    relist(db, iid, sites, at(60), 40)                     # … and again
    assert turn(s, db, sites, at(73)) == [] and db.item(iid)["next_drop_at"] == iso(day(74))
    assert turn(s, db, sites, at(74)) == [f"{iid}:auto_1"] and pricedrop.relist_due(db, db.item(iid), now=at(75)) == day(90)
    made = snapshot(db)
    assert [(r["stage"], r["status"], r["old_price"], r["new_price"]) for r in made] == [("auto_1", "done", 40, 36)] * 6
    assert len({r["id"] for r in made}) == 6 and events(db, "price_drop_clock") == 2  # one row per site and cycle


def test_a_cut_planned_for_the_old_listing_is_never_made_on_the_new_one(s, db, said, at):
    """A cut still waiting for its next try when the item is listed again: the new listing keeps her price until
    its own day 14."""
    iid = live(db, {"depop": NOW}, price=40)
    depop = Site(40, fail="Save stayed disabled")
    assert turn(s, db, {"depop": depop}, at(14)) == [f"{iid}:auto_1"]
    assert rows(db, iid)[("depop", "auto_1")]["status"] == "pending" and depop.saves == 0   # tried again in 6 hours
    depop.fail = None
    relist(db, iid, {"depop": depop}, at(30), 40)
    assert turn(s, db, {"depop": depop}, at(30)) == []
    row = rows(db, iid)[("depop", "auto_1")]
    assert row["status"] == "skipped" and row["error"] == "the listing was posted again after this cut was planned"
    assert depop.saves == 0 and depop.price == 40
    assert turn(s, db, {"depop": depop}, at(44)) == [f"{iid}:auto_1"] and depop.price == 36 and depop.saves == 1


def test_a_listing_is_never_cut_twice_when_one_site_alone_was_posted_again(s, db, said, at):
    """One site posted again by itself, beside a site that never went live: the item's clock is still 7 days after
    its first live site, so the new cycle's cut is due at once — for the new listing only."""
    iid = live(db, {"poshmark": NOW, "depop": NOW, "vinted": None}, price=40)
    sites = {"poshmark": Site(40), "depop": Site(40)}
    assert turn(s, db, sites, at(21)) == [f"{iid}:auto_1"]                           # the clock: day 7
    db.upsert_listing(iid, "depop", posted_at=iso(at(25)), url=URLS["depop"] + "?new")
    sites["depop"].price = 40
    assert turn(s, db, sites, at(26)) == [f"{iid}:auto_1"]
    assert (sites["poshmark"].saves, sites["poshmark"].price) == (1, 36)             # never a second cut there
    assert (sites["depop"].saves, sites["depop"].price) == (2, 36)
    assert [turn(s, db, sites, at(n)) for n in (27, 30, 36)] == [[], [], []] and len(snapshot(db)) == 3
    assert events(db, "price_drop_clock") == 1


# ---------------------------------------------------------------- WO41's records

def test_wo41s_rows_are_left_alone_and_auto_2_is_never_made_again(s, db, said, at):
    """The live database on the day of the change: an item with both of WO41's cuts (day 30 and day 60); one with the
    first, its second due in 5 days by the old schedule; one whose second was waiting for its next try."""
    both = live(db, {"poshmark": NOW - timedelta(days=70), "depop": NOW - timedelta(days=70)}, seq=1, price=40)
    first = live(db, {"poshmark": NOW - timedelta(days=55)}, seq=2, price=40)
    waiting = live(db, {"vinted": NOW - timedelta(days=61)}, seq=3, price=40)
    for mp in ("poshmark", "depop"):
        old_cut(db, both, mp, "auto_1", NOW - timedelta(days=40))
        old_cut(db, both, mp, "auto_2", NOW - timedelta(days=10), old=36.0, new=32.0)
    old_cut(db, first, "poshmark", "auto_1", NOW - timedelta(days=25))
    old_cut(db, waiting, "vinted", "auto_1", NOW - timedelta(days=31))
    old_cut(db, waiting, "vinted", "auto_2", NOW - timedelta(days=1), status="pending", old=36.0, new=32.0,
            retry=iso(NOW + timedelta(hours=3)))
    db.set_item(both, drop_stage=2, last_drop_at=iso(NOW - timedelta(days=10)), next_drop_at=None)
    db.set_item(first, drop_stage=1, last_drop_at=iso(NOW - timedelta(days=25)), next_drop_at=iso(day(5)))
    db.set_item(waiting, drop_stage=2, last_drop_at=iso(NOW - timedelta(days=1)), next_drop_at=None)
    before = snapshot(db)
    for n in (0, 5, 6, 30, 90):
        assert pricedrop.plan(db, day(n)) == []
    assert snapshot(db) == before                          # not a row changed, none added: no auto_2 for `first`
    assert [db.item(i)["drop_stage"] for i in (both, first, waiting)] == [2, 1, 2]
    assert [db.item(i)["next_drop_at"] for i in (both, first, waiting)] == [None, None, None]
    assert pricedrop.relist_due(db, db.item(both), now=NOW) == day(-40)              # long due: the relist's part
    assert events(db, "price_drop_clock") == 0
    sites = {"poshmark": Site(40), "depop": Site(40)}
    relist(db, both, sites, at(1), 40)                     # listed again: its new cycle makes ONE cut, an auto_1
    assert turn(s, db, sites, at(14)) == [] and turn(s, db, sites, at(15)) == [f"{both}:auto_1"]
    mine = [r for r in snapshot(db) if r["item_id"] == both]
    assert sorted(r["stage"] for r in mine) == ["auto_1"] * 4 + ["auto_2"] * 2 and sites["depop"].price == 36
    assert [r for r in mine if r["created_at"] < iso(NOW)] == [r for r in before if r["item_id"] == both]
    assert [turn(s, db, sites, at(n)) for n in (16, 40, 70)] == [[], [], []] and db.item(both)["drop_stage"] == 1


# ---------------------------------------------------------------- her own price, the list

def test_her_no_drop_never_stops_her_own_price(s, db, said):
    """Before WO71 her "price 30" for a 'no drop' item was let in and then stopped right before the Save."""
    iid = live(db, {"poshmark": NOW - timedelta(days=3)}, price=40)
    pricedrop.exclude(db, iid)
    pricedrop.owner_price(db, iid, 30)
    posh = Site(40)
    drop_all(s, db, {"poshmark": posh})
    assert (posh.saves, posh.price) == (1, 30) and said.ops == [f"✓ {pricedrop.short_name(db, iid)}: $30 on Poshmark"]
    db.upsert_listing(iid, "poshmark", status="sold")      # … a sale still does
    pricedrop.owner_price_rows = None
    row = db.conn.execute("SELECT * FROM price_changes WHERE item_id=?", (iid,)).fetchone()
    db.conn.execute("UPDATE price_changes SET status='pending' WHERE id=?", (row["id"],))
    drop_all(s, db, {"poshmark": posh})
    assert db.conn.execute("SELECT error FROM price_changes WHERE id=?", (row["id"],)).fetchone()[0] == \
        "sold or taken down on a site" and posh.saves == 1


def test_the_list_shows_each_items_cut_and_its_relist_date(s, db, said):
    soon = live(db, {"poshmark": NOW - timedelta(days=3)}, seq=1)
    cut = live(db, {"poshmark": NOW - timedelta(days=20)}, seq=2)
    late = live(db, {"poshmark": NOW - timedelta(days=45)}, seq=3)
    kept = live(db, {"poshmark": NOW - timedelta(days=5)}, seq=4)
    sold = live(db, {"poshmark": NOW - timedelta(days=5), "depop": NOW - timedelta(days=6)}, seq=5)
    fresh = live(db, {"poshmark": NOW - timedelta(days=1), "depop": None}, seq=6)
    pricedrop.exclude(db, kept)
    db.upsert_listing(sold, "depop", status="sold")
    assert pricedrop.plan(db, NOW) == [f"{cut}:auto_1"]
    assert pricedrop.listing_text(db, NOW) == [                                      # the soonest date first
        f"{late} {TITLE} — live on all since 2026-10-06 — no cut: past day 30 — the relist comes first · "
        "relist 2026-11-05 (due now)",
        f"{cut} {TITLE} — live on all since 2026-10-31 — cut made 2026-11-20 · relist 2026-11-30 (in 10 days)",
        f"{soon} {TITLE} — live on all since 2026-11-17 — cut 2026-12-01 (in 11 days) · relist 2026-12-17 (in 27 days)",
        f"{kept} {TITLE} — live on all since 2026-11-15 — no cut: the owner said no drop · relist 2026-12-15 (in 25 days)",
        f"{sold} {TITLE} — live on all since 2026-11-15 — no cut: sold or taken down on a site",
        f"{fresh} {TITLE} — no cut: not live on all sites yet"]
    assert asyncio


# ---------------------------------------------------------------- WO71: Depop's Kids gender for a cut; a retry after a fix

def test_a_depop_kids_listing_gets_its_gender_for_the_edit_page(db):
    """Live 2026-11-27: 13 of the day-14 cuts on Kids listings refused by Depop's edit page ("Please select a gender")
    — posted before Depop asked for one, their fields carry none: the item's own is sent with the price."""
    iid = live(db, {"depop": NOW - timedelta(days=15)})
    db.upsert_listing(iid, "depop", fields_json={"category": "Kids > Bottoms > Pants"})
    db.set_item(iid, facts={"kids_gender": "boys", "kids_gender_confidence": 0.9})
    row = db.listing(iid, "depop")
    assert pricedrop._fields(row, db)["gender"] == "Boys"
    db.set_item(iid, facts={"kids_gender": "girls", "kids_gender_confidence": 0.55})      # not sure: Depop's Unisex
    assert pricedrop._fields(row, db)["gender"] == "Unisex"
    db.set_item(iid, owner_kids_gender="girls")                                          # hers: always
    assert pricedrop._fields(row, db)["gender"] == "Girls"
    db.upsert_listing(iid, "depop", fields_json={"category": "Women > Bottoms > Pants"})   # not Kids: none
    assert "gender" not in pricedrop._fields(db.listing(iid, "depop"), db)
    db.upsert_listing(iid, "depop", fields_json={"category": "Kids > Tops > Sweaters", "gender": "Boys"})
    assert pricedrop._fields(db.listing(iid, "depop"), db)["gender"] == "Boys"           # one it was posted with


def test_the_cuts_a_site_refused_are_tried_again_at_once_after_a_fix(db):
    a = live(db, {"depop": NOW - timedelta(days=15)}, seq=1)
    b = live(db, {"depop": NOW - timedelta(days=15)}, seq=2)
    pricedrop.plan(db, NOW)
    later = NOW + timedelta(hours=6)
    for iid, why in ((a, "Depop refused the change (Please select a gender | Gender: marked invalid)"),
                     (b, "the price field wasn't found")):
        db.conn.execute("UPDATE price_changes SET error=?, attempts=1, retry_at=? WHERE item_id=?", (why, iso(later), iid))
    assert pricedrop.due_rows(db, "depop", NOW) == []
    assert pricedrop.retry_now(db, "depop", refused="select a gender") == [a]
    assert [r["item_id"] for r in pricedrop.due_rows(db, "depop", NOW)] == [a]
    assert pricedrop.retry_now(db, "poshmark") == []
