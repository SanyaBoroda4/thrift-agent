"""WO70 §4: the poster loop itself (the three site workers, stub posters — no browser, no network) with the faults found
live on 2026-11-26 injected: each run must end with every item posted where it can be, never silence. (A site turned
away / signed out holding nobody else: tests/test_parallel.py::test_one_site_turned_away_never_stops_the_others.)"""
import asyncio

import pytest

from thrift_agent import memory
from thrift_agent.db import DB
from thrift_agent.post import parallel
from test_crosslist_flow import _item, _settings
from test_parallel import Timed, fake_open, quick  # noqa: F401 — the fixture


def _run_bounded(s, db, ps, seconds=60.0):
    async def go():
        await asyncio.wait_for(parallel.run_parallel(s, db, ps, dry=False, stage="form", opener=fake_open,
                                                     until_idle=True), seconds)
    asyncio.run(go())


def test_memory_warning_the_whole_run_still_posts_every_item_on_every_site(tmp_path, quick, monkeypatch):
    """Live 2026-11-26: her Mac at pressure "warning" from 3:43 PM — the poster made 15 price drops and listed nothing
    for good. Now each site's listings wait WARNING_WAIT at most, then go."""
    monkeypatch.setattr(memory, "level_now", lambda now=None, read=None: 2)
    monkeypatch.setattr(memory, "WARNING_WAIT", 0.3)
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    items = [_item(db, n) for n in (1, 2)]
    ps = {"poshmark": Timed("poshmark", 0.05), "depop": Timed("depop", 0.05), "vinted": Timed("vinted", 0.05)}
    _run_bounded(s, db, ps)
    for mp in ("poshmark", "depop", "vinted"):
        assert all(db.listing(i, mp)["status"] == "posted" for i in items), mp
    assert db.conn.execute("SELECT COUNT(*) FROM events WHERE kind='memory_override'").fetchone()[0] == 3


def test_memory_critical_waits_and_says_why_never_posts_under_her_hands(tmp_path, quick, monkeypatch):
    """"critical" still holds new listings (WO54 §4, her laptop first) — and the wait is on record for thrift-api
    (the heartbeat's memory.waiting), not silence."""
    monkeypatch.setattr(memory, "level_now", lambda now=None, read=None: 4)
    monkeypatch.setattr(memory, "WARNING_WAIT", 0.3)
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    iid = _item(db, 1)
    ps = {"poshmark": Timed("poshmark", 0.05), "depop": Timed("depop", 0.05), "vinted": Timed("vinted", 0.05)}
    with pytest.raises((asyncio.TimeoutError, TimeoutError)):
        _run_bounded(s, db, ps, seconds=3.0)                           # it waits (never idle with work held)
    assert ps["poshmark"].calls == [] and db.listing(iid, "depop")["status"] == "queued"
    assert set(memory.beat(db)["waiting"]) >= {"poshmark"}
