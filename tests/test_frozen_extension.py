"""The frozen Thrift Chrome (Alex, 2026-11-28 — live that morning: after the Mac's night asleep the Thrift Chrome came
up with its extension connected, "0 tabs in 0 windows", holding a Vinted and a Depop job it never ran; every job of
those sites after it was refused "another … job is running", a SALE's take-downs among them, for an hour):

- the bridge: a job taken (or taken again) that says nothing in 3 minutes is ended as "not taken" and frees its site;
  the second time in a row on a site — or a refusal naming such a job — the Thrift Chrome is restarted (at most once
  per 10 minutes, only with the lid open); a sale's take-down is handed before any other job of its site;
- the driver: a job the extension refused before it began, or never took, is `NotStarted` (nothing opened);
- the take-downs: a NotStarted one spends none of the API's three attempts and is tried again a minute later; after a
  restart the pending take-downs are asked for at once and go before anything else on their site;
- the 30-day relist, option (b): a look or a delete that never started is no relist failure and no press — that site
  waits (a delete that ran and didn't take still counts).
The stand-ins are test_bridge.py's, test_sales_mac.py's and test_wo71_relist.py's."""
import asyncio
from datetime import timedelta

import pytest
from test_bridge import TOKEN, _bridge, _poster, run, selectors  # noqa: F401
from test_crosslist_flow import _item, _settings
from test_sales_mac import Taker, _task, api  # noqa: F401
from test_wo41 import NOW
from test_wo71_relist import (_clock_at_now, db, posted_again, s, said, site_row, sites, states,  # noqa: F401
                              turn, up)

from thrift_agent import bridge as bm
from thrift_agent import health, sales
from thrift_agent import relistcycle as rc
from thrift_agent.db import DB
from thrift_agent.post import ext_driver
from thrift_agent.post.base import NotStarted, PosterError

PAYLOAD = {"fields": {}, "copy": {}, "price": 1, "photos": []}


def taken(b: bm.Bridge, site: str, mode: str = "delist", at: float = 100.0, **payload) -> bm.Job:
    """A job the extension took at monotonic time `at` (no socket: handed by hand)."""
    job = b.submit(site, mode, {**PAYLOAD, **payload})
    b.queue.remove(job)
    job.handed = at
    return job


# ---------------------------------------------------------------- the bridge

def test_a_job_taken_and_never_spoken_of_for_3_minutes_is_ended_not_taken_and_frees_its_site():
    async def go():
        b = bm.Bridge(TOKEN, port=0)
        seen = []
        b.on_ext_event = seen.append
        job = taken(b, "vinted")
        other = b.submit("vinted", "verify", {"listing_url": "u"})
        assert b._busy("vinted") and b._next() is None                     # the site held by the silent one
        assert b.expire_silent(100.0 + 179) == [] and job.final is None
        assert b.expire_silent(100.0 + 181) == [job]
        assert job.silent and job.done and job.final["stage"] == "not_taken" and job.final["message"] == bm.NOT_TAKEN
        assert (await job.wait(("error",), 1))["stage"] == "not_taken"     # a driver still waiting hears it
        assert job.cancelled                                               # the extension told to let it go
        assert not b._busy("vinted") and b._next() is other                # the site is free
        assert seen[-1] == {"event": "not_taken", "site": "vinted", "mode": "delist", "job": job.id}
        assert bm.ext_event_row(seen[-1]) == ("ext_job_not_taken", {"site": "vinted", "mode": "delist", "job": job.id})
        assert b.expire_silent(100.0 + 999) == []                          # once
        assert b.strikes == {"vinted": 1} and b.frozen_why is None
        assert ext_driver.not_started(job.final)
    run(go())


def test_a_job_the_extension_spoke_of_is_never_ended_by_the_rule():
    b = bm.Bridge(TOKEN, port=0)
    job = taken(b, "depop")
    b._event({"event": "progress", "job_id": job.id, "what": "tab opened"})
    assert b.expire_silent(100.0 + 999) == [] and job.final is None and b.strikes == {"depop": 0}


def test_the_second_in_a_row_restarts_the_thrift_chrome_once_with_the_lid_open():
    b = bm.Bridge(TOKEN, port=0)
    restarts, why = [], []

    def restart():
        restarts.append(1)
        why.append(b.restart_why)

    def tick(t, window=True):
        return b.watch_tick(t, window, lambda: None, lambda line: None, restart_chrome=restart)
    seen = []
    b.on_ext_event = seen.append
    taken(b, "vinted", at=100.0)
    assert tick(100.0 + 181) is None and b.strikes == {"vinted": 1} and restarts == []
    taken(b, "vinted", mode="orders", at=290.0)
    assert tick(290.0 + 181, window=False) is None and restarts == []     # the lid closed: it waits
    assert tick(290.0 + 200) == "chrome restarted (frozen)" and restarts == [1]
    assert why == ["frozen: a vinted orders job taken and never spoken of in 3 min"] and b.restart_why is None
    assert seen[-1] == {"event": "frozen", "why": "a vinted orders job taken and never spoken of in 3 min"}
    assert bm.ext_event_row(seen[-1])[0] == "thrift_chrome_frozen" and b.strikes == {}
    taken(b, "vinted", at=500.0)                                          # frozen again at once: not restarted before
    taken(b, "vinted", mode="verify", at=510.0)                           # 10 minutes have passed
    assert tick(510.0 + 181) is None and b.frozen_why and restarts == [1]
    assert tick(490.0 + bm.FROZEN_AGAIN + 1) == "chrome restarted (frozen)" and restarts == [1, 1]


def test_a_busy_refusal_naming_a_ghost_job_is_a_strike_and_a_real_word_of_that_site_resets():
    """Live 2026-11-28 7:12 AM: "another vinted job is running (vinted-02c637bf73)" — a job the extension took and never
    ran. With the silent one ended, the refusal is the second strike: the Thrift Chrome is restarted."""
    b = bm.Bridge(TOKEN, port=0)
    ghost = taken(b, "vinted", at=100.0)
    b.expire_silent(100.0 + 181)
    asked = b.submit("vinted", "delist", {**PAYLOAD, "takedown": True})
    b._event({"event": "error", "job_id": asked.id, "stage": "busy", "page": "unknown",
              "message": f"another vinted job is running ({ghost.id})"})
    assert b.strikes == {"vinted": 2} and "never spoke of" in b.frozen_why
    # a refusal naming a job really in hand (one it speaks of) is no strike; a word of Depop's leaves Vinted's count
    c = bm.Bridge(TOKEN, port=0)
    busy = taken(c, "vinted")
    c._event({"event": "progress", "job_id": busy.id, "what": "photos 3/6"})
    second = c.submit("vinted", "verify", {"listing_url": "u"})
    c._event({"event": "error", "job_id": second.id, "stage": "busy", "message": f"another vinted job is running "
                                                                                    f"({busy.id})"})
    assert c.strikes == {"vinted": 0} and c.frozen_why is None
    c.strikes["vinted"] = 1
    depop = taken(c, "depop")
    c._event({"event": "step", "job_id": depop.id, "name": "photos", "ok": True})
    assert c.strikes == {"vinted": 1, "depop": 0}
    c._event({"event": "step", "job_id": busy.id, "name": "title", "ok": True})
    assert c.strikes["vinted"] == 0


def test_a_sales_take_down_is_handed_before_older_jobs_of_its_site():
    b = bm.Bridge(TOKEN, port=0)
    check = b.submit("depop", "dry_run", PAYLOAD)
    read = b.submit("depop", "orders", {"orders_url": "u"})
    down = b.submit("depop", "delist", {"listing_url": "x", "takedown": True})
    vinted = b.submit("vinted", "verify", {"listing_url": "v"})
    assert b._next() is down                     # Depop's take-down first
    assert b._next() is vinted                   # Depop is busy with it; Vinted's own oldest
    down.final, down.done = {"event": "result"}, True
    assert b._next() is check and read in b.queue


# ---------------------------------------------------------------- the driver

def test_a_job_never_taken_or_refused_as_busy_is_not_started(tmp_path, selectors, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bm, "PICKUP_TIMEOUT", 0.3)

    async def go():
        b = await _bridge()
        try:
            p = _poster("vinted", b, selectors("hide"))
            with pytest.raises(NotStarted, match="never took the job"):
                await p.delist("https://www.vinted.com/items/55-flats")
            assert not b.queue

            async def refuse():
                for _ in range(200):
                    jobs = [j for j in b.jobs.values() if not j.done]
                    if jobs:
                        b._event({"event": "error", "job_id": jobs[0].id, "stage": "busy", "page": "unknown",
                                  "message": "another vinted job is running (vinted-02c637bf73)"})
                        return jobs[0]
                    await asyncio.sleep(0.01)
            p.takedown_job = True
            task = asyncio.create_task(refuse())
            with pytest.raises(NotStarted, match="another vinted job is running"):
                await p.delist("https://www.vinted.com/items/56-flats")
            job = await task
            assert job.payload.get("takedown") is True                   # a sale's job: handed first
        finally:
            await b.close()
    run(go())
    assert issubclass(NotStarted, PosterError)
    assert health.kind_of("vinted delist: another vinted job is running (vinted-02c637bf73)") == health.INFRA
    assert health.kind_of(f"vinted dry_run: {bm.NOT_TAKEN}") == health.INFRA


# ---------------------------------------------------------------- the take-downs

def test_a_take_down_never_started_spends_no_attempt_and_is_tried_again_a_minute_later(tmp_path, api, monkeypatch):  # noqa: F811
    st = _settings(tmp_path)
    d = DB(st.path("db"))
    iid = _item(d)
    d.upsert_listing(iid, "depop", status="posted", url="https://depop.example/x")
    api.tasks = [_task(d, iid, "depop")]
    sales.fetch_tasks(d, ["depop"], force=True)
    sales._NOT_BEFORE.clear()
    taker = Taker(raises=NotStarted("depop delist: another depop job is running (depop-aa6c3903b6)"))
    assert asyncio.run(sales.run_takedown("depop", taker, d, None)) is True
    row = d.conn.execute("SELECT status, attempts, error FROM takedowns").fetchone()
    assert row["status"] == "pending" and row["attempts"] == 0 and row["error"].startswith("not started: ")
    assert not [c for c in api.calls if c[1].startswith("/tasks/t_")]       # nothing reported: no attempt spent
    assert taker.takedown_job is False                                       # (set only around its own job)
    assert asyncio.run(sales.run_takedown("depop", taker, d, None)) is False  # a minute's wait
    sales._NOT_BEFORE.clear()                                                # (its minute is over)
    taker.raises = None
    assert asyncio.run(sales.run_takedown("depop", taker, d, None)) is True
    assert d.listing(iid, "depop")["status"] == "delisted"
    assert next(b for _, p, b, _ in api.calls if p == f"/tasks/{_task(d, iid, 'depop')['id']}")["result"] == "done"


def test_after_a_restart_the_take_downs_are_asked_for_at_once_and_go_first(tmp_path, api):  # noqa: F811
    st = _settings(tmp_path)
    d = DB(st.path("db"))
    iid = _item(d)
    sales._NOT_BEFORE["t_x"] = 1e12
    assert not sales.take_first(d) and not sales.first_waits(d, "vinted")
    sales.takedowns_first(d, "frozen: a vinted orders job taken and never spoken of in 3 min")
    assert sales._NOT_BEFORE == {}                                           # the new Chrome: every one may go now
    assert sales.take_first(d) is True and sales.take_first(d) is False      # GET /tasks forced once
    assert not sales.first_waits(d, "vinted")                                # nothing pending: nothing held
    api.tasks = [_task(d, iid, "vinted")]
    sales.fetch_tasks(d, ["vinted"], force=True)
    assert sales.first_waits(d, "vinted") and not sales.first_waits(d, "depop")
    d.kv_set(sales.FIRST, '{"at": "2026-11-28T12:00:00+00:00", "why": "x", "asked": true}')   # long ago: over
    assert not sales.first_waits(d, "vinted")


def test_the_site_turn_waits_for_a_take_down_right_after_a_restart(tmp_path, api, monkeypatch):  # noqa: F811
    from thrift_agent.post import parallel
    st = _settings(tmp_path)
    d = DB(st.path("db"))
    iid = _item(d)
    api.tasks = [_task(d, iid, "vinted")]
    sales.takedowns_first(d, "frozen")
    slept = []

    async def nap(sec):
        slept.append(sec)
    monkeypatch.setattr(parallel.asyncio, "sleep", nap)
    taker = Taker(raises=NotStarted("vinted delist: the extension never took the job in 3.0 min (nothing was opened)"))
    monkeypatch.setattr(parallel, "delist_ready", lambda mp, poster: None)
    assert asyncio.run(parallel.takedowns("vinted", taker, d, None, sites=["vinted"])) is True    # tried: not started
    assert [p for _, p, _, _ in api.calls if p == "/tasks"] == ["/tasks"]                          # asked at once
    assert asyncio.run(parallel.takedowns("vinted", taker, d, None, sites=["vinted"])) is True    # held: it waits
    assert slept == [5] and len(taker.urls) == 1


# ---------------------------------------------------------------- the 30-day relist, option (b)

def test_a_relist_look_or_delete_that_never_started_is_no_failure_and_the_site_waits(s, db, sites, said):  # noqa: F811
    a, b2 = up(db, seq=1, days=41, on=("vinted",)), up(db, seq=2, days=40, on=("vinted",))
    rc.plan(s, db, NOW)
    sites["vinted"].seen = NotStarted("Vinted interest: another vinted job is running (vinted-02c637bf73)")
    assert turn(s, db, "vinted") is True
    assert sites["vinted"].deletes == [] and states(db, a) == {"vinted": "due"} and rc.failed_today(s, db) == []
    assert turn(s, db, "vinted", NOW + timedelta(minutes=9)) is False and len(sites["vinted"].looks) == 1  # it waits
    sites["vinted"].seen = {"state": "live", "ours": True, "busy": [], "unknown": []}
    sites["vinted"].gone = NotStarted("vinted delist: the extension never took the job in 3.0 min (nothing opened)")
    t = NOW + timedelta(minutes=11)
    assert turn(s, db, "vinted", t) is True and len(sites["vinted"].deletes) == 1
    row = site_row(db, a, "vinted")
    assert row["deleted_at"] is None and int(row["tries"] or 0) == 0 and row["state"] == "due"   # no press, no try
    assert rc.failed_today(s, db, t) == [] and rc.paused(db) is None
    assert db.listing(a, "vinted")["status"] == "posted"
    # a delete that ran and didn't take still counts (and the next one waits behind it)
    sites["vinted"].gone = {"gone": False, "error": "Delete pressed, but Vinted's own list still shows it"}
    t2 = t + timedelta(minutes=11)
    assert turn(s, db, "vinted", t2) is True and site_row(db, a, "vinted")["tries"] == 1
    assert len(rc.failed_today(s, db, t2)) == 1 and states(db, b2) == {"vinted": "due"}


def test_resume_forgets_the_failures_and_the_waits(s, db, sites, said):  # noqa: F811
    iid = up(db, on=("depop",))
    rc.plan(s, db, NOW)
    row = site_row(db, iid, "depop")
    rc.note_failure(db, row, "one", NOW)
    rc._site_wait(s, db, row, "busy", NOW)
    rc.resume(db, "chat", NOW + timedelta(minutes=1))
    assert rc._failures(db) == [] and rc._site_waits(db) == {}
    assert rc.note_failure(db, row, "the same listing again", NOW + timedelta(minutes=2)) is True
