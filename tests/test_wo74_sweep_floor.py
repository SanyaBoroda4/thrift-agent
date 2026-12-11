"""WO74 7e (the owner, 2026-12-11): the Nov 9 order-list loop — Mon 2026-11-09, 8:03:51 → 9:47:06 AM, Poshmark's order
list (/order/sales → /seller-hub/sales) loaded every 20 seconds, 154 times (the Poshmark profile's History: three runs,
8:03:51–8:23:55, 8:38:17–8:52:41, 9:29:55–9:47:06, the gaps the lid closed and a self-test; 150 of 153 gaps 10–30 s).

The cause, from the snapshot: Poshmark paused for item failures at 8:03:51 (event `site_paused`, the snowsuit's
"12 Months"), the same second the loop began; the day's first sweep was due (the last at 5:28 AM). On each idle turn
(parallel.IDLE, 20 s) the sweep loaded the list, then stepped aside (orders.Yielded) for a waiting listing —
`_posh_waiting` asked runner.next_job, which doesn't know the pause, so a listing the paused worker would never start
was always "waiting" — and a sweep that stepped aside recorded nothing (no orders_swept, no orders_failed: that day's
log has none for Poshmark), so it was due again at the very next turn. It ended when the poster was stopped (9:47:10).

The fix: two sweeps of a site never start closer than orders.FLOOR, whatever asks (each start recorded, a step aside
logged); and a paused Poshmark (or HOLD_UNSHIPPED holding a publish) is no listing to step aside for."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from thrift_agent import health, notify, orders, sales
from thrift_agent.db import DB
from thrift_agent.post import parallel, runner

from test_crosslist_flow import _item, _settings

NY = ZoneInfo("America/New_York")


def ny(y, m, d, hh, mm=0, ss=0) -> datetime:
    return datetime(y, m, d, hh, mm, ss, tzinfo=NY).astimezone(timezone.utc)


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "state.db")


@pytest.fixture
def mac(monkeypatch):
    """The Mac with the lid open, the API set up, no PAUSE; the private chat and the API recorded."""
    said, posted = [], []
    monkeypatch.setattr(notify, "say", said.append)
    monkeypatch.setattr(notify, "ops", lambda text, **k: said.append(text) or True)
    monkeypatch.setattr(sales, "call", lambda db, path, body: posted.append((path, body)) or True)
    monkeypatch.setattr(orders.power, "lid_closed", lambda: False)
    monkeypatch.setattr(orders, "enabled", lambda s: True)
    monkeypatch.setattr(runner, "_paused", lambda db: None)
    return SimpleNamespace(said=said, posted=posted)


def events(db, kind: str) -> int:
    return db.conn.execute("SELECT COUNT(*) FROM events WHERE kind=?", (kind,)).fetchone()[0]


# ---------------------------------------------------------------- the loop's trigger, replayed

def test_the_nov_9_loop_a_sweep_that_steps_aside_waits_its_floor(db, mac):
    """8:03:51 → 9:47:06 AM, an idle turn every 20 s, the day's first sweep due and a listing always "waiting": the
    reader loads the order list and steps aside every time (live: 154 loads) — now once per FLOOR."""
    orders._put(db, orders.KV_SWEPT, "poshmark", ny(2026, 11, 9, 5, 28, 21).isoformat())   # the last, 5:28 AM
    loads = []

    async def read_and_step_aside():                     # read_poshmark: the list opened, then a job "waiting"
        loads.append(clock["t"])
        raise orders.Yielded

    clock = {}

    async def morning():
        t, end = ny(2026, 11, 9, 8, 3, 51), ny(2026, 11, 9, 9, 47, 6)
        while t <= end:
            clock["t"] = t
            await orders.maybe_sweep(SimpleNamespace(), db, "poshmark", read_and_step_aside, gap=None, now=t)
            t += timedelta(seconds=20)

    asyncio.run(morning())
    assert 1 < len(loads) <= 6                                             # ≤ one every 20 minutes (live: 154)
    assert all(b - a >= orders.FLOOR for a, b in zip(loads, loads[1:]))
    assert events(db, "orders_yielded") == len(loads)                     # each step aside on record now
    assert orders._kv(db, orders.KV_SWEPT)["poshmark"] == ny(2026, 11, 9, 5, 28, 21).isoformat()   # no read counted


def test_a_paused_poshmark_is_no_listing_to_step_aside_for(tmp_path, monkeypatch):
    """The trigger itself: `_posh_waiting` said "a listing could start" for a Poshmark the paused worker never posts on.
    Now it follows the turn: paused → no; HOLD_UNSHIPPED holding a publish → no; a sale's take-down → always yes."""
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    _item(db)
    monkeypatch.setattr(notify, "say", lambda text: None)
    monkeypatch.setattr(notify, "ops_photo", lambda path, caption, **k: None)
    assert parallel._posh_waiting(s, db, False) is True                  # a priced item, Poshmark posting: step aside
    health.pause(db, "poshmark", "site: after picking '12 Months' the size menu neither showed Done nor closed",
                 health.SITE, error="size menu", say=False)
    assert parallel._posh_waiting(s, db, False) is False                 # paused (Nov 9): nothing will start
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, listing_url, title, status, attempts, fetched_at) "
                    "VALUES ('t1', 'i_x', 'poshmark', 'u', 'x', 'pending', 0, '2026-11-09T13:03:51+00:00')")
    assert parallel._posh_waiting(s, db, False) is True                  # a sale's take-down runs even paused
    db.conn.execute("DELETE FROM takedowns")
    health.resume(db, "poshmark", say=False, force=True)
    (s.path("control") / "HOLD_UNSHIPPED").write_text("", encoding="utf-8")
    assert parallel._posh_waiting(s, db, False) is False                 # publishing held: the turn starts none


# ---------------------------------------------------------------- the floor, whatever asks

def test_two_sweeps_of_a_site_never_start_closer_than_the_floor(db, mac):
    t = ny(2026, 12, 9, 15, 0)
    calls = []

    async def read():
        calls.append(1)
        return []

    def sweep(site, at):
        return asyncio.run(orders.sweep(SimpleNamespace(), db, site, read, now=at))   # as `thrift orders --sweep`

    assert sweep("poshmark", t)["status"] == "swept"
    again = sweep("poshmark", t + timedelta(minutes=5))
    assert again["status"] == "too_soon" and again["next"] == (t + orders.FLOOR).isoformat(timespec="seconds")
    assert "the next from Wed Dec 9, 3:20 PM" in orders.sweep_line(again)
    assert sweep("depop", t + timedelta(minutes=5))["status"] == "swept"      # another site: its own floor
    assert sweep("poshmark", t + orders.FLOOR)["status"] == "swept"
    assert len(calls) == 3
    orders._put(db, orders.KV_SWEPT, "poshmark", (t - timedelta(hours=7)).isoformat())   # the schedule says due …
    assert not orders.due(db, "poshmark", t + orders.FLOOR + timedelta(minutes=1))       # … the floor says not yet
    assert orders.due(db, "poshmark", t + 2 * orders.FLOOR)


def test_a_failed_or_stopped_sweep_counts_as_a_start(db, mac):
    t = ny(2026, 12, 9, 15, 0)

    async def broken():
        raise RuntimeError("Poshmark's sales list didn't load in 25 s")

    assert asyncio.run(orders.sweep(SimpleNamespace(), db, "poshmark", broken, now=t))["status"] == "failed"
    assert asyncio.run(orders.sweep(SimpleNamespace(), db, "poshmark", broken,
                                    now=t + timedelta(minutes=2)))["status"] == "too_soon"


def test_the_schedule_is_kept_the_evening_pair_twenty_minutes_apart(db, mac):
    """WO66: a sweep at 8:30 PM, and at 8:50 PM again for a site whose last sweep still had a parcel to ship — the
    schedule's shortest gap, which the floor (20 minutes) keeps."""
    async def to_ship():
        return [{"order_id": "6aa000000000000000000002", "status": "to_ship", "status_text": "Sold",
                 "sold_at": ny(2026, 12, 9, 10, 0).isoformat()}]

    evening = ny(2026, 12, 9, 20, 30)
    orders._put(db, orders.KV_SWEPT, "poshmark", ny(2026, 12, 9, 14, 30).isoformat())
    assert orders.due(db, "poshmark", evening)
    assert asyncio.run(orders.sweep(SimpleNamespace(), db, "poshmark", to_ship, now=evening))["status"] == "swept"
    assert not orders.due(db, "poshmark", ny(2026, 12, 9, 20, 49))
    assert orders.due(db, "poshmark", ny(2026, 12, 9, 20, 50))             # the last look still goes


def test_a_start_stamped_in_the_future_holds_nothing(db):
    now = ny(2026, 12, 9, 15, 0)
    orders._put(db, orders.KV_TRIED, "vinted", (now + timedelta(hours=2)).isoformat())    # a clock set back
    assert orders.too_soon(db, "vinted", now) is None
    orders._put(db, orders.KV_TRIED, "vinted", (now - timedelta(minutes=19)).isoformat())
    assert orders.too_soon(db, "vinted", now) == now + timedelta(minutes=1)
