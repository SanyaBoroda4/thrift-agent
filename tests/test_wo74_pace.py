"""WO74 §8 on the Mac (the owner's decisions, 2026-12-11) — Poshmark's pace (4), a restriction as one event (6), no
relist on Poshmark (5), Poshmark's take-downs first (1a) and in the quiet hours (1b), a brand-field edit once (4).
Nothing here reads a real site: the browser, Poshmark's pages and the API are stand-ins."""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from test_crosslist_flow import _settings

from thrift_agent import (alarm, crosslist, edits, formcheck, health, notify, photocheck, poshpace, poshread, postcheck,
                          quiet, quietctl, reconcile, relistcycle, sales)
from thrift_agent.db import DB
from thrift_agent.post import parallel

NY = ZoneInfo("America/New_York")
USER = "hershop"


def ny(day: int, h: int, m: int = 0) -> datetime:
    return datetime(2026, 12, day, h, m, tzinfo=NY).astimezone(timezone.utc)


@pytest.fixture
def db(tmp_path):
    s = _settings(tmp_path)
    return DB(s.path("db"))


@pytest.fixture
def said(monkeypatch):
    out = []
    monkeypatch.setattr(notify, "say", out.append)
    monkeypatch.setattr(notify, "group", lambda text, *a, **k: out.append(f"GROUP {text}"))
    return out


def closet_page(status="active", rows=3) -> str:
    state = {"$_closet": {"closetUserInfo": {"data": {"status": status}},
                          "listingsPostData": {"data": [{"id": f"{n:024x}", "title": "x", "price_amount": {"val": "20"}}
                                                        for n in range(rows)]}}}
    return f"<script>window.__INITIAL_STATE__ = {json.dumps(state)};</script>"


def live_rows(db, n: int) -> None:
    for k in range(n):
        db.upsert_listing(f"i_26120{k}_aaaaaa", "poshmark", status="posted", url=f"https://poshmark.com/listing/x-{k:024x}",
                          listing_id=f"{k:024x}", posted_at="2026-11-01T00:00:00+00:00")


# --- §8 4: the budget ------------------------------------------------------------------------------------------------

@pytest.mark.posh_pace
def test_a_change_only_from_9_am_to_9_pm_and_2_to_6_minutes_after_the_last(db):
    assert poshpace.may_change(db, "list", ny(11, 8, 59)) == "outside 9 AM – 9 PM"
    assert poshpace.may_change(db, "list", ny(11, 21, 0)) == "outside 9 AM – 9 PM"
    assert poshpace.may_change(db, "list", ny(11, 9, 0)) is None
    poshpace.changed(db, "list", ny(11, 9, 0))
    assert poshpace.may_change(db, "price", ny(11, 9, 1)) == "the gap between two changes"
    assert poshpace.may_change(db, "price", ny(11, 9, 6, )) is None               # 2–6 minutes at most


@pytest.mark.posh_pace
def test_ten_edits_a_day_and_a_new_listing_still_goes(db):
    t = ny(11, 10)
    for n in range(10):
        poshpace.changed(db, "price" if n % 2 else "text", t + timedelta(minutes=10 * n), gap=0)
    later = t + timedelta(hours=3)
    assert poshpace.may_change(db, "edit", later) == "10 edits today"
    assert poshpace.may_change(db, "list", later) is None                         # a new listing isn't an edit
    assert poshpace.may_change(db, "edit", ny(12, 10)) is None                    # the next New York day


def test_a_real_edit_replaces_a_dry_one_still_waiting(db):
    """Live 2026-12-13: `thrift marks --apply --dry-run` queued a DRY text edit on Poshmark; the real `--apply` was then
    refused "in flight" — the dry run waits for the next day's change window. A dry edit saves nothing: a real one
    replaces it while it waits; a dry one never replaces anything, and two real ones are never in flight."""
    iid = "i_261101_148e26"
    dry = edits.queue(db, iid, "text", {"poshmark": {"title": "x"}}, dry=True)
    assert edits.queue(db, iid, "text", {"poshmark": {"title": "x"}}, dry=True) == []
    real = edits.queue(db, iid, "text", {"poshmark": {"title": "x"}})
    assert real and real != dry
    rows = {r["id"]: r for r in db.conn.execute("SELECT * FROM listing_edits WHERE item_id=?", (iid,))}
    assert rows[dry[0]]["status"] == "skipped" and rows[dry[0]]["error"] == edits.REPLACED
    assert rows[real[0]]["status"] == "pending" and not rows[real[0]]["dry"]
    assert edits.queue(db, iid, "text", {"poshmark": {"title": "y"}}) == []                  # never two real ones
    assert edits.queue(db, iid, "text", {"poshmark": {"title": "y"}}, dry=True) == []        # a dry one waits behind
    db.conn.execute("UPDATE listing_edits SET status='saving' WHERE id=?", (real[0],))
    other = edits.queue(db, "i_x", "text", {"poshmark": {}}, dry=True)
    db.conn.execute("UPDATE listing_edits SET status='saving' WHERE id=?", (other[0],))
    assert edits.queue(db, "i_x", "text", {"poshmark": {}}) == []                            # a dry run under way


def test_without_the_pace_nothing_waits(db):
    poshpace.changed(db, "list", ny(11, 3))
    assert poshpace.may_change(db, "edit", ny(11, 3, 1)) is None                   # the tests' default: off


# --- §8 4: never a plain read ----------------------------------------------------------------------------------------

def test_poshread_reads_nothing_without_the_poster_s_browser():
    assert poshread.get("https://poshmark.com/closet/x") == (None, "", "https://poshmark.com/closet/x")


class FakeResp:
    def __init__(self, status, body=None):
        self.status, self.body = status, body

    async def text(self):
        if self.body is None:
            raise RuntimeError("no body")
        return self.body


class FakePage:
    """`pages[url]` = (status, the page as drawn) or (status, as drawn, as Poshmark sent it)."""

    def __init__(self, pages, log):
        self.pages, self.log, self.url = pages, log, ""

    async def goto(self, url, wait_until=None, timeout=None):
        self.log.append(url)
        self.url = url
        spec = self.pages[url]
        return FakeResp(spec[0], spec[2] if len(spec) > 2 else None)

    async def content(self):
        return self.pages[self.url][1]

    async def close(self):
        pass


class FakeCtx:
    def __init__(self, pages, log):
        self.pages, self.log = pages, log

    async def new_page(self):
        return FakePage(self.pages, self.log)


class FakeBrowser:
    def __init__(self, pages, log):
        self.ctx, self.alive = FakeCtx(pages, log), True


def _serve(db_path, pages, log):
    """A Poshmark worker's loop in its own thread, the reader installed on it (as parallel._poshmark_worker does)."""
    ready, stop = threading.Event(), threading.Event()

    def run():
        async def main():
            poshread.install(asyncio.get_running_loop(), FakeBrowser(pages, log), DB(db_path))
            ready.set()
            while not stop.is_set():
                await asyncio.sleep(0.01)
            poshread.uninstall()
        asyncio.run(main())
    t = threading.Thread(target=run, daemon=True)
    t.start()
    ready.wait(5)
    return stop, t


def test_poshread_reads_through_the_browser_never_elsewhere(tmp_path):
    s = _settings(tmp_path)
    DB(s.path("db"))
    url = "https://poshmark.com/listing/abc"
    log = []
    stop, t = _serve(s.path("db"), {url: (200, "<html>ok</html>")}, log)
    try:
        assert poshread.get(url) == (200, "<html>ok</html>", url)
        assert poshread.get("https://www.depop.com/products/x/") == (None, "", "https://www.depop.com/products/x/")
        assert log == [url]                                                       # Poshmark only, in its browser
        assert json.loads(DB(s.path("db")).kv_get(poshpace.READS))["n"] == 1      # counted for the day
    finally:
        stop.set()
        t.join(5)


def test_poshread_takes_the_page_as_poshmark_sent_it(tmp_path, said):
    """Live 2026-12-13: the drawn page (`page.content()`) had lost its `__INITIAL_STATE__` — her closet showed 48
    listings and every look read "unread". The answer's own body carries the state: the closet reads, the lift is seen."""
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    poshpace.note_restricted(db, "test")
    url = "https://poshmark.com/closet/hershop?sort_by=added_desc"
    log = []
    stop, t = _serve(s.path("db"), {url: (200, "<html><body>drawn, no state</body></html>", closet_page())}, log)
    try:
        status, text, _ = poshread.get(url, "look")
        assert status == 200 and "__INITIAL_STATE__" in text
        closet = postcheck.posh_closet("hershop", poshread.getter("look"))
        assert closet["read"] and closet["rows"]
        assert poshpace.note_look(DB(s.path("db")), closet) == "lifted"
    finally:
        stop.set()
        t.join(5)


def test_poshread_reads_nothing_while_restricted_but_the_look(tmp_path, said):
    s = _settings(tmp_path)
    poshpace.note_restricted(DB(s.path("db")), "test")
    url = "https://poshmark.com/closet/hershop"
    log = []
    stop, t = _serve(s.path("db"), {url: (200, closet_page())}, log)
    try:
        assert poshread.get(url) == (None, "", url)
        assert poshread.get(url, "look")[0] == 200
        assert log == [url]
    finally:
        stop.set()
        t.join(5)


# --- §8 6: a restriction is one event --------------------------------------------------------------------------------

def test_the_restriction_pauses_poshmark_once_without_a_test_an_alarm_or_a_group_line(db, said):
    assert poshpace.note_restricted(db, "the closet's own account status 'restricted'", ny(7, 19, 48))
    assert not poshpace.note_restricted(db, "again", ny(7, 20))                    # one event: one line
    p = health.state(db, "poshmark")
    assert (p["kind"], p["page"], p["due"]) == ("account", "restricted", None)     # never tested by itself
    assert crosslist.account_blocked(db, "poshmark")                               # no take-down on it
    assert health.test_due(db, "poshmark", ny(9, 12)) is None
    assert alarm.tick(db, ny(9, 12)) == []                                         # no 🚨
    assert len(said) == 1 and said[0].startswith("⛔ Poshmark restricted the account (seen Mon Dec 7, 7:48 PM")
    assert not any(x.startswith("GROUP") for x in said)
    assert poshpace.may_change(db, "list") == "Poshmark restricted the account"


def test_the_form_banner_is_the_restriction_never_a_human_step(db, said):
    crosslist.block(db, "poshmark", "Poshmark account is restricted", "restricted")
    assert poshpace.restricted(db)["how"] == "the form's 'account is restricted' banner"
    assert len(said) == 1 and "🔐" not in said[0]


def test_the_closet_shows_the_restriction(tmp_path, db, said):
    s = _settings(tmp_path)
    live_rows(db, 6)
    got = asyncio.run(reconcile.run(s, db, {}, now=ny(7, 19, 48), get=lambda url: (200, closet_page("restricted", 0), url)))
    assert got["restricted"] == "the closet's own account status 'restricted'" and poshpace.restricted(db)


def test_an_empty_closet_while_we_hold_live_listings_is_a_restriction(tmp_path, db, said):
    s = _settings(tmp_path)
    live_rows(db, 6)
    got = asyncio.run(reconcile.run(s, db, {}, now=ny(7, 19, 48), get=lambda url: (200, closet_page("active", 0), url)))
    assert "lists no listing" in got["restricted"]


def test_one_look_a_day_and_the_lift_said_once_nothing_resumes(tmp_path, db, said):
    s = _settings(tmp_path)
    poshpace.note_restricted(db, "test", ny(7, 19, 48))
    assert not poshpace.look_due(db, ny(8, 12))                                     # not a day yet
    assert poshpace.look_due(db, ny(8, 20))
    assert asyncio.run(reconcile.look(s, db, {}, now=ny(8, 20), get=lambda u: (200, closet_page("restricted", 0), u))) \
        == "still"
    assert not poshpace.look_due(db, ny(9, 8))
    assert poshpace.look_due(db, ny(9, 20, 30))
    assert asyncio.run(reconcile.look(s, db, {}, now=ny(9, 20, 30), get=lambda u: (200, closet_page(), u))) == "lifted"
    assert said[-1].startswith("✅ Poshmark shows her closet again (3 listings on its first page)")
    assert poshpace.restricted(db) and health.state(db, "poshmark")                # nothing resumes by itself
    assert "posh-restore" in poshpace.resume_refused(db)
    poshpace.note_restored(db)
    assert poshpace.resume_refused(db) is None


def test_no_row_is_recorded_gone_while_restricted(db, said):
    poshpace.note_restricted(db, "test")
    live_rows(db, 1)
    row = db.listing("i_261200_aaaaaa", "poshmark")
    assert photocheck._gone(db, row, "poshmark", "its own data: its listing page answers 404", False) is False
    assert db.listing("i_261200_aaaaaa", "poshmark")["status"] == "posted"


class PoshPoster:
    username = USER

    def __init__(self, closet):
        self.public_get = lambda url: (200, closet, url)

    async def set_availability(self, ctx, url, available, shots=None):
        return None                                                           # "gone already"


def test_a_take_down_finding_its_listing_gone_while_restricted_records_nothing(db, said, monkeypatch):
    monkeypatch.setattr(sales, "call", lambda *a, **k: True)
    live_rows(db, 6)
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, listing_url, status, fetched_at) VALUES "
                    "('t1', 'i_261200_aaaaaa', 'poshmark', 'https://poshmark.com/listing/x', 'pending', ?)",
                    (ny(9, 21).isoformat(),))
    assert asyncio.run(sales.run_takedown("poshmark", PoshPoster(closet_page("restricted", 0)), db, None))
    assert db.listing("i_261200_aaaaaa", "poshmark")["status"] == "posted"       # hidden, not gone
    assert db.conn.execute("SELECT status FROM takedowns WHERE id='t1'").fetchone()[0] == sales.WAITING
    assert poshpace.restricted(db)


def test_a_take_down_finding_its_listing_gone_on_an_open_account_is_gone(db, said, monkeypatch):
    monkeypatch.setattr(sales, "call", lambda *a, **k: True)
    live_rows(db, 6)
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, listing_url, status, fetched_at) VALUES "
                    "('t1', 'i_261200_aaaaaa', 'poshmark', 'https://poshmark.com/listing/x', 'pending', ?)",
                    (ny(9, 21).isoformat(),))
    asyncio.run(sales.run_takedown("poshmark", PoshPoster(closet_page("active", 3)), db, None))
    assert db.listing("i_261200_aaaaaa", "poshmark")["status"] == "delisted" and not poshpace.restricted(db)


# --- §8 4: the closet, the photo check, the form check -----------------------------------------------------------

@pytest.mark.posh_pace
def test_the_closet_at_most_every_2_hours_in_the_daytime(db):
    assert reconcile.due(db, ny(11, 7).timestamp()) is False                     # 7 AM
    assert reconcile.due(db, ny(11, 9).timestamp())
    db.kv_set(reconcile.AT, str(ny(11, 9).timestamp()))
    assert not reconcile.due(db, ny(11, 10, 30).timestamp())
    assert reconcile.due(db, ny(11, 11).timestamp())


@pytest.mark.posh_pace
def test_the_photo_check_reads_on_poshmark_only_what_we_changed_once_a_day(db):
    db.upsert_listing("i_261201_aaaaaa", "poshmark", status="posted", url="https://poshmark.com/listing/a-1",
                      posted_at="2026-11-01T00:00:00+00:00")
    db.conn.execute("UPDATE listings SET photos_read_at='2026-12-10T15:00:00+00:00' WHERE item_id='i_261201_aaaaaa'")
    db.conn.execute("INSERT INTO items (id, batch_id, seq, status, dir, created_at, updated_at) VALUES "
                    "('i_261201_aaaaaa', 'b1', 1, 'posted', 'x', '2026-11-01T00:00:00+00:00', "
                    "'2026-11-01T00:00:00+00:00')")
    assert photocheck.candidates(db, ny(11, 12)) == []                           # nothing of ours changed it
    db.conn.execute("INSERT INTO price_changes (id, item_id, marketplace, stage, status, done_at, created_at, "
                    "updated_at) VALUES ('p1', 'i_261201_aaaaaa', 'poshmark', 'auto_1', 'done', "
                    "'2026-12-11T14:00:00+00:00', '2026-12-11T14:00:00+00:00', '2026-12-11T14:00:00+00:00')")
    assert [r["item_id"] for r in photocheck.candidates(db, ny(11, 12))] == ["i_261201_aaaaaa"]
    assert photocheck.candidates(db, ny(11, 22)) == []                           # 10 PM: daytime only
    poshpace.note_restricted(db, "test")
    assert photocheck.candidates(db, ny(11, 12)) == []                           # never while restricted


@pytest.mark.posh_pace
def test_the_poshmark_form_check_is_weekly_in_the_daytime(tmp_path, db):
    s = _settings(tmp_path)
    s.data["formcheck"] = {"enabled": True, "anywhere": True}
    assert formcheck.due(s, db, "poshmark", ny(11, 3)) is None                    # 3 AM: never at night
    assert formcheck.due(s, db, "poshmark", ny(11, 15)) == "the weekly check"
    formcheck._taken(db, "poshmark", "the weekly check", ny(11, 15))
    assert formcheck.due(s, db, "poshmark", ny(14, 15)) is None                   # 3 days on
    assert formcheck.due(s, db, "poshmark", ny(18, 15)) == "the weekly check"
    poshpace.note_restricted(db, "test")
    assert formcheck.due(s, db, "poshmark", ny(18, 15)) is None                   # never while restricted


# --- §8 5, the brand edit, 1a, 1b --------------------------------------------------------------------------------------

def test_poshmark_is_never_deleted_and_relisted(db):
    db.upsert_listing("i_261201_aaaaaa", "poshmark", status="posted", url="https://poshmark.com/listing/a-1",
                      posted_at="2026-10-01T00:00:00+00:00")
    db.upsert_listing("i_261201_aaaaaa", "depop", status="posted", url="https://www.depop.com/products/a/",
                      posted_at="2026-10-01T00:00:00+00:00")
    now = ny(11, 12)
    assert "never deleted" in relistcycle.stays(db.listing("i_261201_aaaaaa", "poshmark"), now)
    assert relistcycle.stays(db.listing("i_261201_aaaaaa", "depop"), now) is None


def test_a_poshmark_brand_edit_gets_one_try(db, said):
    db.conn.execute("INSERT INTO listing_edits (id, item_id, marketplace, kind, payload, status, attempts, created_at, "
                    "updated_at) VALUES ('e1', 'i_261201_aaaaaa', 'poshmark', 'brand', '{}', 'saving', 0, ?, ?)",
                    (ny(11, 12).isoformat(), ny(11, 12).isoformat()))
    row = db.conn.execute("SELECT * FROM listing_edits WHERE id='e1'").fetchone()
    edits._failed(db, row, "the brand box reads ''", "the Stuart Weitzman flats")
    assert db.conn.execute("SELECT status FROM listing_edits WHERE id='e1'").fetchone()[0] == "failed"
    assert "It's hers to set in the Poshmark app" in said[-1]


def test_a_sale_s_poshmark_take_down_goes_first_on_the_whole_mac(tmp_path, db, said):
    s = _settings(tmp_path)
    assert not parallel.posh_takedown_first(s, db)
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, listing_url, status, fetched_at) VALUES "
                    "('t1', 'i_261200_aaaaaa', 'poshmark', 'https://poshmark.com/listing/x', 'pending', ?)",
                    (ny(9, 21).isoformat(),))
    assert parallel.posh_takedown_first(s, db)
    poshpace.note_restricted(db, "test")
    assert not parallel.posh_takedown_first(s, db)                    # restricted: it can't — Depop / Vinted go on


@pytest.mark.posh_quiet
def test_poshmark_take_downs_in_the_quiet_hours_until_march():
    assert quiet.takedown_sites(now=ny(11, 10)) == ["poshmark"]
    assert quiet.takedown_sites(now=datetime(2027, 3, 8, 15, tzinfo=timezone.utc)) == []


@pytest.mark.posh_quiet
@pytest.mark.quiet_on
def test_the_quiet_tick_keeps_the_poster_for_poshmark_s_take_downs_only(db):
    assert quietctl.decide(ny(11, 10), db) == "stop-posh"
    assert quietctl.decide(ny(11, 15), db, stopped=True) == "start"


def test_without_it_the_quiet_hours_stay_whole(tmp_path, db):
    assert quiet.takedown_sites() == []


def test_the_quiet_beat_tells_thrift_api_every_2_minutes(db, monkeypatch):
    posted = []

    class Client:
        def post(self, path, body):
            posted.append((path, body))
            return {}
    monkeypatch.setattr(sales, "api", lambda: Client())
    assert sales.quiet_beat(db, ["poshmark"], lid_closed=False, now=1000.0)
    assert not sales.quiet_beat(db, ["poshmark"], lid_closed=False, now=1060.0)
    assert sales.quiet_beat(db, ["poshmark"], lid_closed=True, now=1130.0)
    assert posted == [("/heartbeat", {"source": "mac-quiet", "info": {"takedown_sites": ["poshmark"], "lid": "open"}}),
                      ("/heartbeat", {"source": "mac-quiet", "info": {"takedown_sites": ["poshmark"], "lid": "closed"}})]


def test_the_closet_reading_carries_the_account_status():
    got = postcheck.posh_closet(USER, get=lambda url: (200, closet_page("restricted", 0), url))
    assert got == {"read": True, "rows": [], "account": "restricted"}


def test_the_dec_7_restriction_is_recorded_once_from_its_trace(db, said):
    for k in range(20):
        db.upsert_listing(f"i_26120{k:02d}_bbbbbb", "poshmark", status="delisted",
                          error="gone from Poshmark (its own data: its listing page answers 404) — not relisted")
        db.conn.execute("UPDATE listings SET updated_at='2026-12-09T15:00:00+00:00' WHERE item_id=?",
                        (f"i_26120{k:02d}_bbbbbb",))
    assert poshpace.seed(db) is True
    assert poshpace.restricted(db)["since"] == "2026-12-08T00:31:20+00:00"
    assert said[0].startswith("⛔ Poshmark restricted the account (seen Mon Dec 7, 7:31 PM")
    assert poshpace.seed(db) is False                                        # once


def test_no_trace_no_seed(db, said):
    assert poshpace.seed(db) is False and not poshpace.restricted(db) and said == []


def test_poshread_never_blocks_a_running_loop(tmp_path):
    """A caller on a thread running an event loop (the poster's main loop: the housekeeping, eBay's backfill) gets
    "unread" at once — reads go through asyncio.to_thread."""
    s = _settings(tmp_path)
    DB(s.path("db"))
    url = "https://poshmark.com/listing/abc"
    log = []
    stop, t = _serve(s.path("db"), {url: (200, "<html>ok</html>")}, log)

    async def on_a_loop():
        direct = poshread.get(url)
        threaded = await asyncio.to_thread(poshread.get, url)
        return direct, threaded
    try:
        direct, threaded = asyncio.run(on_a_loop())
        assert direct == (None, "", url) and threaded[0] == 200 and log == [url]
    finally:
        stop.set()
        t.join(5)


@pytest.mark.posh_pace
def test_poshmark_s_sold_orders_are_read_once_a_day_before_the_9_pm_list(db, monkeypatch):
    from thrift_agent import orders, power
    monkeypatch.setattr(power, "lid_closed", lambda: False)
    assert not orders.due(db, "poshmark", ny(11, 8, 5))                     # the 8 AM first: not on Poshmark any more
    assert not orders.due(db, "poshmark", ny(11, 16))
    assert orders.due(db, "poshmark", ny(11, 20, 31))                        # 8:30 PM, for the 9 PM list
    db.kv_set(orders.KV_SWEPT, json.dumps({"poshmark": ny(11, 20, 31).isoformat()}))
    db.kv_set(orders.KV_TRIED, json.dumps({"poshmark": ny(11, 20, 31).isoformat()}))
    assert not orders.due(db, "poshmark", ny(11, 20, 52))                   # no parcel waiting: no 8:50 look
    db.kv_set(orders.KV_OPEN, json.dumps({"poshmark": 1}))
    assert orders.due(db, "poshmark", ny(11, 20, 52))                        # WO66: a parcel still waiting
    assert orders.due(db, "depop", ny(11, 8, 5))                             # the other sites as before
    poshpace.note_restricted(db, "test")
    assert not orders.due(db, "poshmark", ny(12, 20, 31))                   # never while restricted


@pytest.mark.posh_quiet
@pytest.mark.quiet_on
def test_while_restricted_the_quiet_hours_stop_everything_as_before(db, said):
    """Nothing can be taken down on a restricted Poshmark: the poster has nothing to stay up for in her quiet hours."""
    poshpace.note_restricted(db, "test")
    assert quietctl.quiet_takedown_sites(db, now=ny(11, 10)) == []
    assert quietctl.decide(ny(11, 10), db) == "stop"
    poshpace.end(db)
    assert quietctl.decide(ny(11, 10), db) == "stop-posh"


def test_an_owner_pause_on_a_restricted_poshmark_never_holds_depop_and_vinted(tmp_path, db, said):
    """The owner's own `thrift pause poshmark` (kind "owner": take-downs would run under it) on top of the recorded
    restriction: no Poshmark take-down can run, so a pending one never makes Depop and Vinted wait (WO74 §8 1a)."""
    s = _settings(tmp_path)
    health.owner_pause(db, "poshmark")
    poshpace.note_restricted(db, "test")
    assert poshpace.restricted(db) and health.state(db, "poshmark")["owner"]    # the owner's pause is kept as it was
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, listing_url, status, fetched_at) VALUES "
                    "('t1', 'i_261200_aaaaaa', 'poshmark', 'https://poshmark.com/listing/x', 'pending', ?)",
                    (ny(9, 21).isoformat(),))
    assert not parallel.may_take_down(s, db, "poshmark")
    assert not parallel.posh_takedown_first(s, db)
