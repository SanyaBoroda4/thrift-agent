"""WO74 2d (the owner, 2026-12-11): the per-sale reads of WO72 (salestatus.py) — "its ship-by is today or tomorrow"
never once the ship-by has passed, and ONE read of a sale every 6 hours at most, whatever the run asking.

Live Nov 29 → Dec 7: her Sequin pants' Poshmark order (ship by Mon Nov 30 on the old 7-day clock) had its order page
read 56 times — 52 of them "its ship-by is today or tomorrow", 37 after the ship-by had passed — by every kind of run:
24 a sweep's, 18 the 2-hourly "soon", 11 the evening's, 3 her ask; 31 of the gaps under an hour (Nov 30 04:21 UTC: an
evening run, a sweep's and a "soon" read it three times in 90 seconds). The Depop sale beside it: 52 reads."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from thrift_agent import notify, orders, sales, salestatus
from thrift_agent.db import DB

NY = ZoneInfo("America/New_York")
OID = "6aa000000000000000000001"                       # a made-up order id (24 hex, Poshmark's shape)


def ny(y, m, d, hh, mm=0) -> datetime:
    return datetime(y, m, d, hh, mm, tzinfo=NY).astimezone(timezone.utc)


def sequin(**kw) -> dict:
    """The sale as thrift-api held it: her own Poshmark listing, sold Mon Nov 23 5:32 PM, ship by Mon Nov 30."""
    out = {"id": "s_sequin", "marketplace": "poshmark", "order_id": OID, "title": "Sequin Burgundy Pants",
           "sold_at": "2026-11-23T22:32:39+00:00", "ship_by": "2026-11-30", "status": "unmatched", "shipped_at": None}
    out.update(kw)
    return out


class FakeApi:
    def __init__(self, rows):
        self.rows = rows

    def get(self, path, params=None):
        return {"sales": self.rows}


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "state.db")


@pytest.fixture(autouse=True)
def quiet(monkeypatch):
    monkeypatch.setattr(notify, "say", lambda text: None)
    monkeypatch.setattr(sales, "call", lambda db, path, body: True)
    salestatus.forget_cache()
    yield
    salestatus.forget_cache()


def api(monkeypatch, *rows):
    monkeypatch.setattr(sales, "api", lambda: FakeApi(list(rows)))
    monkeypatch.setattr(salestatus, "CACHE_FOR", 0.0)       # the simulated days ask thrift-api every turn


def swept_with_its_order_page(db, at: datetime) -> None:
    """Poshmark's sweep read the order's own page itself (orders.read_poshmark, DETAILS): the first way settled
    everything but the ship-by reason."""
    orders._put(db, orders.KV_SWEPT, "poshmark", at.isoformat())
    orders.working(db, "poshmark", [{"order_id": OID, "via": "order page"}])


def started_kinds(db) -> list[str]:
    return [json.loads(r["detail"])["kind"] for r in
            db.conn.execute("SELECT detail FROM events WHERE kind='sale_reads_started' ORDER BY rowid")]


# ---------------------------------------------------------------- the ship-by reason

def test_the_ship_by_reason_never_fires_once_the_ship_by_has_passed(db):
    state = orders.read_state(db, "poshmark")
    state.update(ok_at=ny(2026, 11, 29, 8), seen={OID: "order page"})
    why = lambda at: salestatus.reasons(sequin(), state, at)          # noqa: E731
    assert why(ny(2026, 11, 29, 9, 34)) == ["its ship-by is today or tomorrow"]     # Sun: tomorrow
    assert why(ny(2026, 11, 30, 23, 59)) == ["its ship-by is today or tomorrow"]    # Mon: today
    assert why(ny(2026, 12, 1, 0, 1)) == []                                         # Tue: past — its sweep reads it
    assert why(ny(2026, 12, 7, 19, 30)) == []
    assert not salestatus.soon(sequin(), ny(2026, 12, 1, 9))
    assert salestatus.soon(sequin(ship_by="2026-12-02"), ny(2026, 12, 1, 9))


# ---------------------------------------------------------------- at most once every 6 hours, whatever the run

def test_three_runs_in_90_seconds_read_the_sale_once(db, monkeypatch):
    """Live Nov 30, 04:21 UTC (11:21 PM Sunday, the Mac awake again): an evening run, a sweep's run and a "soon" run
    started one after another, each reading the same order page — now the first reads it, the others find it read."""
    api(monkeypatch, sequin())
    at = datetime(2026, 11, 30, 4, 21, 17, tzinfo=timezone.utc)
    swept_with_its_order_page(db, at)
    salestatus.ask(db, "poshmark", at)                       # the 11:21 PM sweep asked for its per-sale reads
    reads = []

    async def read(sale):
        reads.append(sale["id"])
        return {"status": "to_ship", "status_text": "Sold / sold / Shipping Label Created", "via": "order page",
                "found": True}

    async def idle_turns():
        for n in range(12):                                 # an idle turn every 10 s for two minutes
            await salestatus.turn(None, db, "poshmark", read, at + timedelta(seconds=10 * n), pace=0)

    asyncio.run(idle_turns())
    assert started_kinds(db) == ["evening", "sweep", "soon"]   # the three runs still start, as live …
    assert reads == ["s_sequin"]                                # … and the sale is read ONCE (live: three times)


def test_the_live_week_replayed_reads_a_sale_at_most_every_6_hours(db, monkeypatch):
    """Sun Nov 29 9:30 AM → Tue Dec 8: every run kind on its schedule (a sweep every 6 hours, the evening's, the
    2-hourly "soon", her ask once a day), an idle turn every 5 minutes. The overdue Poshmark order (its sweep reads its
    page) is read while its ship-by is tomorrow or today, after that only when she asks for every open sale; the Depop
    sale no orders read ever shows ("not in its orders read", live 52 reads) at most once every 6 hours."""
    depop = {"id": "s_depop", "marketplace": "depop", "order_id": None, "title": "Moncler Down Snowsuit",
             "sold_at": "2026-11-27T06:13:55+00:00", "ship_by": "2026-12-02", "status": "matched", "shipped_at": None}
    api(monkeypatch, sequin(), depop)
    clock = {}
    reads: dict[str, list[datetime]] = {"s_sequin": [], "s_depop": []}
    kinds: dict[str, list[str]] = {"s_sequin": [], "s_depop": []}

    async def read(sale):
        reads[sale["id"]].append(clock["t"])
        kinds[sale["id"]].append(salestatus._kv(db, salestatus.KV_RUN)[sale["marketplace"]]["kind"])
        return {"status": "to_ship", "status_text": "Sold / Shipping Label Created", "via": "order page", "found": True}

    async def week():
        t, end = ny(2026, 11, 29, 9, 30), ny(2026, 12, 8, 0, 0)
        while t < end:
            clock["t"] = t
            local = t.astimezone(NY)
            if local.minute == 0 and local.hour in (2, 8, 14, 20):         # the sweeps, every 6 hours
                swept_with_its_order_page(db, t)
                orders._put(db, orders.KV_SWEPT, "depop", t.isoformat())   # Depop's read works — the sale not in it
                for site in ("poshmark", "depop"):
                    salestatus.ask(db, site, t)
            if local.hour == 18 and local.minute == 0:
                salestatus.request_all(db, ["poshmark", "depop"], t)      # `thrift orders --read-sales`
            for site in ("poshmark", "depop"):
                await salestatus.turn(None, db, site, read, t, pace=0)
            t += timedelta(minutes=5)

    asyncio.run(week())
    assert set(started_kinds(db)) == {"sweep", "evening", "soon", "now"}   # every kind of run asked
    for sid, times in reads.items():
        gaps = [b - a for a, b in zip(times, times[1:])]
        assert all(g >= salestatus.GAP for g in gaps), (sid, [str(g) for g in gaps])
    posh = [(x.astimezone(NY).date().isoformat(), k) for x, k in zip(reads["s_sequin"], kinds["s_sequin"])]
    scheduled = [day for day, kind in posh if kind != "now"]
    assert set(scheduled) == {"2026-11-29", "2026-11-30"} and len(scheduled) <= 6   # while due tomorrow / today …
    after = [day for day, kind in posh if day > "2026-11-30"]
    assert len(after) == 7 and all(kind == "now" for day, kind in posh if day > "2026-11-30")   # … then her ask only,
    assert len(posh) <= 13                                                 # once a day (live: 56, 37 of them after)
    assert 20 <= len(reads["s_depop"]) <= 36                               # ~4 a day for 8.6 days (live: 52 in 11)


def test_a_sale_due_tomorrow_is_still_read_but_not_twice_in_6_hours(db, monkeypatch):
    api(monkeypatch, sequin(ship_by="2026-12-10", sold_at="2026-12-08T15:00:00+00:00"))
    t = ny(2026, 12, 9, 14, 0)                                             # Wed 2:00 PM, ship by Thu
    swept_with_its_order_page(db, t - timedelta(hours=6))
    reads, clock = [], {}

    async def read(sale):
        reads.append(clock["t"])
        return {"status": "to_ship", "via": "order page", "found": True}

    async def day():
        for at in (t, t + timedelta(hours=2), t + timedelta(hours=6, minutes=1), ny(2026, 12, 9, 20, 30),
                   ny(2026, 12, 9, 20, 50), ny(2026, 12, 10, 2, 0)):
            clock["t"] = at
            salestatus.request_all(db, ["poshmark"], at)                   # her ask on top of every scheduled run
            for k in range(3):
                await salestatus.turn(None, db, "poshmark", read, at + timedelta(seconds=20 * k), pace=0)

    asyncio.run(day())
    assert reads == [t, t + timedelta(hours=6, minutes=1)]   # 2:00 PM, 8:01 PM; 8:30 / 8:50 PM and 2:00 AM: under 6 h


def test_a_failed_read_is_tried_once_more_then_waits_6_hours_like_any(db, monkeypatch):
    api(monkeypatch, sequin(ship_by="2026-12-10", sold_at="2026-12-08T15:00:00+00:00"))
    t = ny(2026, 12, 9, 15, 0)
    calls = []

    async def read(sale):
        calls.append(1)
        raise RuntimeError("the order page carried no state")

    async def runs():
        for minutes in (0, 1, 11, 22, 60, 300, 371, 372):
            at = t + timedelta(minutes=minutes)
            salestatus.request_all(db, ["poshmark"], at)                   # a new run each time: none starts it over
            await salestatus.turn(None, db, "poshmark", read, at, pace=0)

    asyncio.run(runs())
    assert len(calls) == 3                                                 # 3:00, 3:11, then 9:11 PM (6 h after)
    last = salestatus._kv(db, salestatus.KV_READ)["s_sequin"]
    assert last["tries"] == 3 and last["error"]


def test_when_a_sale_may_be_read_again():
    now = datetime(2026, 12, 9, 20, 0, tzinfo=timezone.utc)
    assert salestatus.GAP == timedelta(hours=6)
    assert salestatus.free({}, now)
    assert not salestatus.free({"at": (now - timedelta(hours=5, minutes=59)).isoformat()}, now)
    assert salestatus.free({"at": (now - timedelta(hours=6)).isoformat()}, now)
    assert salestatus.free({"at": (now - timedelta(minutes=10)).isoformat(), "error": "x", "tries": 1}, now)
    assert not salestatus.free({"at": (now - timedelta(minutes=10)).isoformat(), "error": "x", "tries": 2}, now)
    assert salestatus.free({"at": (now + timedelta(hours=3)).isoformat()}, now)          # a clock set back
