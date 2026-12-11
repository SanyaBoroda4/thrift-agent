"""Parallel posting (WO33 A1): three site workers instead of the item-by-item loop. An approved item goes to Poshmark,
Depop and Vinted at the same time — about the slowest site's minute, not the sum.

- Poshmark: its own thread with its own event loop, Playwright instance (the poster's Chrome profile) and database
  connection. Depop and Vinted: asyncio workers in the main loop, beside the extension's bridge (one job per site).
- Each worker, between its own listings: that site's pending take-downs first (`takedowns`, WO33 Part D), then the
  next approved item with a 'queued' row for it, in approval order — one at a time, inside the hours, under its own
  daily cap, a pause after each listing (invariant 6): Poshmark the schedule's human gap (150–420 s), Depop and Vinted
  their own `marketplaces.<m>.gap_seconds` (30–90 s — the owner, 2026-10-11; `crosslist.listing_gap`).
- A failure, a timeout, a login wall or a CAPTCHA on one site never stops the others: that site alone is stopped for
  the window (crosslist.block — Poshmark too, in parallel mode; the owner's PAUSE stays the brake for all).
- The cross rows are queued when the owner approves the price (`feed`), not after Poshmark is live.
- Unchanged: one click per publish, 'posting' at the go-ahead (extension) / before the form (Poshmark), never retried
  blind, the shop check, 3 attempts then skipped.
- The group's line for an item goes out once all its sites are settled (crosslist.announce, under one lock).
- WO41: a worker with no take-down and no listing to do makes its site's next due price drop (pricedrop.run_one); the
  housekeeping starts the stages that fell due and sends the day's ONE "🔻 Prices down" line once they're done.
`poster.parallel: false` keeps the sequential loop (runner.run's own)."""
from __future__ import annotations

import asyncio
import functools
import json
import os
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from thrift_agent import (alerts, catalogs, crosslist, daily, formcheck, health, humansteps, memory, notify, orders,
                          photocheck, poshpace, poshread, power, pricedrop, sales, salestatus)
from thrift_agent.config import Settings
from thrift_agent.db import DB, loads
from thrift_agent.post import runner
from thrift_agent.post.base import AccountBlocked, Outcome, open_browser
from thrift_agent.scheduler import can_post, next_gap, outside_hours, windows

IDLE = 20.0            # a worker with nothing to do looks again after this many seconds
HOUSEKEEPING = 15.0    # the shared duties (heartbeat, feeding the cross rows, requests) run this often
PLAN_EVERY = 600.0     # WO41: the price-drop stages that fell due are looked for this often
ANNOUNCE_LOCK = threading.Lock()


def parallel_ok(s: Settings, ps: dict, once: bool) -> bool:
    """Parallel posting, unless turned off (`poster.parallel: false`), a one-shot run, or a cross site still on the
    Playwright driver (it would need Poshmark's Chrome profile, which the Poshmark worker holds)."""
    if once or not s.get("poster.parallel", True) or not any(mp in crosslist.CROSS for mp in ps):
        return False                                   # (one site alone: nothing to run side by side)
    return not any(getattr(p, "driver", "playwright") == "playwright" for mp, p in ps.items() if mp != "poshmark")


def delist_ready(site: str, poster) -> str | None:
    """None when the site's take-down control is recorded (WO32's gate), else why not — then a take-down is never
    tried there and the owner is asked to mark the item sold by hand."""
    if site == "poshmark":
        from thrift_agent.post import poshmark
        missing = sorted(poshmark.AVAILABILITY_NEEDS & poshmark.UNVERIFIED)
        return f"Poshmark's Not for Sale isn't recorded yet ({', '.join(missing)})" if missing else None
    if getattr(poster, "driver", "") == "api":
        return None                                    # WO57: an API call — no page control to record
    from thrift_agent.post.ext_driver import DELIST_NEEDS, SELECTORS, unverified
    missing = sorted(DELIST_NEEDS.get(site, frozenset()) & unverified(site, getattr(poster, "selectors_path", SELECTORS)))
    what = {"vinted": "Hide", "depop": "Mark as sold"}.get(site, "take-down")
    return f"{crosslist.LABEL[site]}'s {what} isn't recorded yet ({', '.join(missing)})" if missing else None


def quiet_hold(s: Settings, db: DB, what: str = "new", site: str | None = None) -> bool:
    """WO54 §3, the owner's quiet hours (8:30 AM – 2:00 PM, thrift_agent/quiet.py): True when `what` must not start now.
    "new" — a listing, a form check, a test run, a verifying look, an edit, a price drop, an order sweep, the photo
    check, the reconciler, a request: from 8:20 (work in hand finishes). "takedown": the same, unless the owner's
    quiet.allow_takedowns — WO74 §8 1b: or `site` is one of quiet.takedown_sites (Poshmark, until March). "any" — the
    housekeeping, Poshmark's browser itself: 8:30 – 2:00 PM (Poshmark's browser stays for its take-downs then). Inside
    the quiet hours the poster asks for its own stop (the calendar job didn't come), unless it stays for take-downs.
    Never raises."""
    try:
        from thrift_agent import quiet, quietctl
        if not quiet.closing(None, db):
            return False
        allow = quiet.cfg().allow_takedowns
        sites = quietctl.quiet_takedown_sites(db)      # WO74: never Poshmark while restricted
        inside = quiet.is_quiet(None, db)
        if inside and not allow and not sites and not quiet.signin(None, db):    # WO69: "signin now" keeps the poster
            quietctl.ask_stop(s, db, "poster")
        if what == "takedown":
            return not (allow or (site is not None and site in sites))
        if what == "any":
            return inside and not allow and not (site is not None and site in sites)
        return True
    except Exception as e:  # noqa: BLE001 — the quiet hours never stop the poster
        db.log(None, "error", f"quiet hours: {type(e).__name__}: {e}")
        return False


def signin_only(s: Settings, db: DB) -> bool:
    """WO69: inside the quiet hours with the owner's "signin now": the poster opens the human steps' sign-in windows
    and nothing else (no listing, sweep, check, edit, drop, take-down, reconciler, housekeeping line). Never raises."""
    try:
        from thrift_agent import quiet
        return quiet.signin(None, db)
    except Exception:  # noqa: BLE001
        return False


def may_take_down(s: Settings, db: DB, site: str) -> bool:
    """Take-downs run in any hour — they keep a sold item from selling twice — and before any listing, but never with
    the owner's PAUSE (the brake for everything that touches a site), the lid closed (a maintenance wake would cut one
    off half-way), or the site stopped for the window by a login / CAPTCHA / block / check page (it would only meet
    the same wall). WO40: a site stopped for posting failures (three in a row) still takes down what sold. WO54 §3:
    nor in the owner's quiet hours (from 8:20), unless she allows them (quiet.allow_takedowns)."""
    return (not s.flag_set("PAUSE") and power.lid_closed() is not True and not crosslist.account_blocked(db, site)
            and not (site == "poshmark" and poshpace.restricted(db))     # WO74 §8 6: whatever the pause's kind
            and not quiet_hold(s, db, "takedown", site))


def posh_takedown_first(s: Settings, db: DB) -> bool:
    """WO74 §8 1a (the owner, 2026-12-11): a sale's Poshmark take-down goes before every other job on the Mac — while
    one waits and Poshmark can take it down now, Depop and Vinted start nothing new (their own take-downs still go).
    Her Poshmark account is the one at risk: a double sale there means a cancelled Poshmark order."""
    try:
        return bool(sales.pending(db, "poshmark")) and may_take_down(s, db, "poshmark")
    except Exception:  # noqa: BLE001 — never a stalled site
        return False


async def takedowns(site: str, poster, db: DB, ctx, sites: list[str] | None = None, shots: Path | None = None) -> bool:
    """The site's take-downs before its next listing (WO33 Part D): the API asked for every poster site at once, at
    most every `sales.TASKS_EVERY` (WO35: each worker had asked on each idle turn — three workers every 20 s, ~5,600
    calls on 2026-10-09 — and the API's log hit its 0.1 GB daily cap), then one done."""
    sales.fetch_tasks(db, sites or [site], force=sales.take_first(db))   # after a Chrome restart: asked at once
    if await sales.run_takedown(site, poster, db, ctx, ready=delist_ready, shots=shots):
        return True
    if sales.first_waits(db, site):
        # Alex, 2026-11-28: after a restart of the Thrift Chrome a sale's take-downs go first — one the extension
        # refused a moment ago is tried again before anything else runs on this site (sales.FIRST_FOR at most)
        await asyncio.sleep(5)
        return True
    return False


async def relist_turn(s: Settings, db: DB, site: str, poster, ctx) -> bool:
    """2026-11-11: a cancelled sale's item back on this site (thrift_agent/relist.py) — the take-downs' hours and
    rules (any hour but the quiet hours, never with PAUSE, the lid closed or a sign-in page)."""
    from thrift_agent import relist
    if quiet_hold(s, db) or not may_take_down(s, db, site):     # the quiet hours: it waits until 2:00 PM
        return False
    try:
        return await relist.run_one(s, db, site, poster, ctx, shots=s.path("failed") / "shots")
    except AccountBlocked as e:
        crosslist.block(db, site, str(e), e.page, getattr(e, "shot", None))
        return True
    except Exception as e:  # noqa: BLE001 — never the worker's end
        notify.say(f"❌ {crosslist.LABEL.get(site, site)} relist: {type(e).__name__}: {e}")
        return True


async def cycle_turn(s: Settings, db: DB, site: str, poster, ctx, dry: bool) -> bool:
    """WO71: the site's next step of the 30-day relist (thrift_agent/relistcycle.py) — a practice run that was asked
    for, a new listing that went live (the old one `relisted`, the card edited), or the next due listing looked at,
    deleted and put back in line. On an idle turn only (after take-downs, new listings, edits and price drops), with
    the take-downs' rules: never in the quiet hours, with PAUSE, the lid closed or a sign-in page; never in a dry
    run."""
    from thrift_agent import relistcycle
    if dry or quiet_hold(s, db) or not may_take_down(s, db, site):
        return False
    shots = s.path("failed") / "shots"
    try:
        if await relistcycle.serve_record(s, db, site, poster, ctx):        # a page read for a reader to be written
            return True
        if await relistcycle.serve_reader_check(s, db, site, poster, ctx):  # a reader proven on the live site
            return True
        if await relistcycle.serve_practice(s, db, site, poster, ctx, shots=shots):
            return True
        return await relistcycle.run_one(s, db, site, poster, ctx, shots=shots)
    except AccountBlocked as e:
        crosslist.block(db, site, str(e), e.page, getattr(e, "shot", None))
        return True
    except Exception as e:  # noqa: BLE001 — never the worker's end
        notify.say(f"❌ {crosslist.LABEL.get(site, site)} 30-day relist: {type(e).__name__}: {e}")
        return True


async def listing_edit(s: Settings, db: DB, site: str, poster, ctx, sites: list[str], dry: bool) -> bool:
    """WO43: the site's next due listing edit (a department / category change), before a price drop."""
    from thrift_agent import edits
    if quiet_hold(s, db):                            # WO54 §3: no edit starts in the quiet hours (from 8:20)
        return False
    try:
        return await edits.run_one(s, db, site, poster, ctx, sites, dry_poster=dry)
    except AccountBlocked as e:
        crosslist.block(db, site, str(e), e.page, getattr(e, "shot", None))
        return True
    except Exception as e:  # noqa: BLE001 — never the worker's end
        notify.say(f"❌ {crosslist.LABEL.get(site, site)} listing edit: {type(e).__name__}: {e}")
        return True


async def brand_recheck(s: Settings, db: DB, poster, ctx, dry: bool) -> bool:
    """WO59 §5: a Poshmark listing posted with its brand field empty (the brand not on Poshmark's list then) looked
    for again once a week, on an idle turn — never in the quiet hours, with PAUSE, the lid closed or at memory
    pressure. True when one was looked at."""
    from thrift_agent import brandcheck, edits
    if dry or quiet_hold(s, db) or not edits.may_edit(s, db, "poshmark") or not memory.may_start(db, "poshmark")[0]:
        return False
    try:
        brandcheck.seed(db)
        return await brandcheck.run_one(s, db, poster, ctx)
    except AccountBlocked as e:
        crosslist.block(db, "poshmark", str(e), e.page, getattr(e, "shot", None))
        return True
    except Exception as e:  # noqa: BLE001 — never the worker's end
        notify.say(f"❌ Poshmark brand re-check: {type(e).__name__}: {e}")
        return False


async def price_drop(s: Settings, db: DB, site: str, poster, ctx, sites: list[str], dry: bool) -> bool:
    """WO41: the site's next due price drop, on a turn with no take-down and no listing to do. A login / CAPTCHA page
    stops the site for the window, as a listing's would. True when it worked on one."""
    if quiet_hold(s, db):                            # WO54 §3: no price drop starts in the quiet hours (from 8:20)
        return False
    try:
        return await pricedrop.run_one(s, db, site, poster, ctx, sites, dry=dry)
    except AccountBlocked as e:
        crosslist.block(db, site, str(e), e.page, getattr(e, "shot", None))
        return True


def maybe_announce(s: Settings, db: DB, iid: str) -> str | None:
    """The item's group line (or its ops "Added:" line) once its sites are settled — one at a time across the
    workers, so a line never goes out twice."""
    with ANNOUNCE_LOCK:
        return crosslist.announce(s, db, iid)


def feed(s: Settings, db: DB) -> list[str]:
    """WO33: an approved item goes to every site at once — its Depop and Vinted rows are queued as soon as Poshmark's
    would publish (ready, the owner's price — WO33: never held by the gate), not after Poshmark is live. Returns the
    items fed."""
    from thrift_agent import pipeline
    cross = crosslist.enabled(s)
    if not cross:
        return []
    fed = []
    for it in db.items("ready"):
        batch = db.batch(it["batch_id"])
        if batch is not None and batch["status"] == "regroup":
            continue
        if "test" in it.keys() and it["test"]:
            continue                                   # WO45 §2: a test share's item is never listed
        render = (loads(it["renders"]) or {}).get("poshmark")
        if not render or not runner.approved(it, render):
            continue
        if pipeline.settle_twin(s, db, it["id"]) and (db.item(it["id"]) or {"status": ""})["status"] != "ready":
            continue                                   # WO39: priced before the rule (set_price applies it now)
        missing = [mp for mp in cross if db.listing(it["id"], mp) is None]
        if missing and crosslist.queue(s, db, it["id"], missing, why="approved"):
            fed.append(it["id"])
    return fed


@dataclass
class State:
    """What the workers are doing, for the heartbeat and the idle check."""
    busy: dict[str, str | None] = field(default_factory=dict)        # site → the item in hand
    idle_turns: dict[str, int] = field(default_factory=dict)         # site → turns in a row with nothing to do
    lock: threading.Lock = field(default_factory=threading.Lock)

    def set(self, mp: str, iid: str | None) -> None:
        with self.lock:
            self.busy[mp] = iid
            self.idle_turns[mp] = 0 if iid else self.idle_turns.get(mp, 0)

    def idle(self, mp: str) -> None:
        with self.lock:
            self.busy[mp] = None
            self.idle_turns[mp] = self.idle_turns.get(mp, 0) + 1

    def first_busy(self) -> str | None:
        with self.lock:
            return next((iid for iid in self.busy.values() if iid), None)

    def all_idle(self, mps: list[str], turns: int = 2) -> bool:
        with self.lock:
            return all(not self.busy.get(mp) and self.idle_turns.get(mp, 0) >= turns for mp in mps)


async def _rest(flag, seconds: float) -> None:
    """Sleep, waking at once when `flag` (an asyncio.Event or a threading.Event) is set."""
    end = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < end and not flag.is_set():
        await asyncio.sleep(min(0.25, end - time.monotonic()))


async def run_parallel(s: Settings, db: DB, ps: dict, *, dry: bool, stage: str, force_dry: bool = False,
                       opener=open_browser, takedowns=None, until_idle: bool = False) -> None:
    """The poster with its three site workers (see the module). `takedowns(site, poster, db, ctx)` runs a site's pending
    take-downs before its next listing (WO33 Part D). `until_idle`: return once every worker has had nothing to do for
    two turns (the tests); the service never does."""
    stop = asyncio.Event()
    runner._install_stop(stop)
    halt = threading.Event()
    cross = [mp for mp in ps if mp in crosslist.CROSS]
    sites = [*(["poshmark"] if "poshmark" in ps else []), *cross]
    # WO57 rule 5: an eBay take-down is thrift-api's own (it ends the listing by API, at any hour): the Mac never
    # asks for those — it only records them ("ended" in GET /tasks' answer)
    task_sites = [mp for mp in sites if getattr(ps[mp], "driver", "") != "api"]
    if takedowns is None and sales.api() is not None:     # the API is set up (.env): the sales' take-downs too
        takedowns = functools.partial(globals()["takedowns"], sites=task_sites, shots=shots_dir(s))
    bridge, watch = await runner.open_bridge(s, db, ps)
    started = f"Poster started ({f'DRY-RUN, {stage} stage' if dry else 'LIVE'}) — {', '.join(ps)} · parallel"
    if signin_only(s, db):                    # WO69: started for the sign-in windows only — no line, nothing else
        started += " · the sign-in windows only (the owner's 'signin now', quiet hours)"
    else:
        notify.say(f"{started} · {datetime.now():%H:%M}" + (f"\n{runner.why_dry(s, force_dry)}" if dry and s.is_prod
                                                            else ""))
    print(started)
    db.log(None, "poster_started", {"live": not dry, "stage": None if not dry else stage, "pid": os.getpid(),
                                    "parallel": True})
    bad = {mp: why for mp, why in catalogs.check().items() if why}
    if s.get("marketplaces.ebay.enabled", False):          # WO57: eBay's own tables and the items' location
        from thrift_agent import ebay
        if why := ebay.ready(s):
            bad["ebay"] = why
    if bad:
        notify.say("❗ cross-listing off: " + "; ".join(f"{mp}: {why}" for mp, why in bad.items()))
    state = State()
    formcheck.request(db, sites, "the poster started")          # WO52 §3: a form check after every start (a deploy)
    if not dry:
        health.release_asides(db)          # WO54 rule 4: a start is usually a fix — every set-aside item goes again
    thread = None
    if "poshmark" in ps:
        thread = threading.Thread(target=_poshmark_thread, name="poshmark-worker", daemon=True,
                                  args=(s, ps["poshmark"], dry, stage, halt, state, opener, takedowns))
        thread.start()
    awake = power.Awake()
    tasks = []
    try:
        if not signin_only(s, db):          # WO69: "signin now" opens the sign-in windows, nothing else
            await runner.reconcile_stale(s, db, {mp: ps[mp] for mp in cross}, None)   # Poshmark's: in its own worker
        tasks = [asyncio.create_task(_cross_worker(s, db, ps, mp, dry, stop, state, awake, takedowns)) for mp in cross]
        tasks.append(asyncio.create_task(_housekeeping(s, db, ps, cross, dry, stop, state, sites, until_idle)))
        while not stop.is_set():
            if thread is not None and not thread.is_alive() and not halt.is_set():
                notify.say("❌ the Poshmark worker stopped — Depop and Vinted go on; restart the poster for Poshmark")
                thread = None
            await _rest(stop, 1.0)
        print("stop requested — each worker finishes the listing in hand")
    finally:
        stop.set()
        halt.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        if thread is not None:
            await asyncio.to_thread(thread.join)
        awake.hold(False)
        daily.poster_beat(db, stopped=True, busy=None, next_at=None)
        await runner.close_bridge(bridge, watch)


# ---------------------------------------------------------------- Poshmark, in its own thread

def _poshmark_thread(s, poster, dry, stage, halt, state, opener, takedowns) -> None:
    try:
        asyncio.run(_poshmark_worker(s, poster, dry, stage, halt, state, opener, takedowns))
    except Exception as e:  # noqa: BLE001 — said in the ops chat; the main loop sees the thread gone
        notify.say(f"❌ Poshmark worker: {type(e).__name__}: {e}")


CLOSED = ("TargetClosedError", "Target page, context or browser has been closed", "browser has been closed",
          "Browser has been closed", "browser has disconnected", "Target closed", "Browser closed")
RELAUNCH_WAITS = (0.0, 30.0, 120.0, 600.0)    # WO51: Poshmark's browser reopened at once, then after these pauses
PROBE_EVERY = 300.0           # WO52 §4: the browser checked this often even when nothing is posted
IDLE_CLOSE = 600.0            # WO54 §4: no page of ours open in it for this long → Poshmark's browser closes


def browser_closed(error) -> bool:
    """A failure that says the browser, its context or the page is gone (live 2026-10-28: the poster's Chrome quit by
    hand from the Dock; every later call answered "Target page, context or browser has been closed")."""
    return any(c.lower() in str(error or "").lower() for c in CLOSED)


class _Asleep:
    """WO54 §4: Poshmark's browser while it is closed on purpose — what a turn gets as its context. The first page the
    turn opens reopens the browser (Browser.wake), so the turns never see the difference."""

    def __init__(self, browser: Browser):
        self._browser = browser

    async def new_page(self):
        return await (await self._browser.wake()).new_page()

    async def cookies(self, *args, **kwargs):
        return await (await self._browser.wake()).cookies(*args, **kwargs)

    def __getattr__(self, name):
        real = self._browser._ctx
        if real is None:
            raise AttributeError(f"Poshmark's browser is closed while idle (no {name} until a page is opened)")
        return getattr(real, name)


class Browser:
    """WO51: Poshmark's own browser — its persistent context, watched (its "close" event, a call answering that it is
    gone) and reopened when it closes, with back-off (RELAUNCH_WAITS), the login checked again. Only this profile's
    browser is ever closed or opened here — never the Thrift Chrome, never the Google Chrome app as a whole (live
    2026-10-28: the poster held a closed browser for four days; every listing and order sweep failed in 0.0 s).

    WO54 §4 (her laptop comes first): with no page of ours open in it for IDLE_CLOSE (10 minutes), or at once with none
    open when the Mac is short of memory (memory.squeeze), it is closed ON PURPOSE (`sleep`): no loss, no line, no
    failure counted, no form check. `ctx` is then a stand-in whose first new page reopens it (`wake`): the next job —
    a listing, a take-down, an edit, an order sweep — finds it as before, its login checked by that job's own page."""

    def __init__(self, s, db, poster, opener):
        self.s, self.db, self.poster, self.opener = s, db, poster, opener
        self.pw = self._ctx = None
        self.alive = False
        self.opened = False           # the first opening (the poster's start) checks no login: the first listing does
        self.tries, self.next_try = 0, 0.0
        self.why = ""                 # why it was lost: "the browser closed" (its own event) = closed by hand
        self.probed = time.monotonic()
        self.asleep = False           # WO54 §4: closed on purpose (idle, short of memory) — the next page reopens it
        self.slept_why = ""
        self.pages = 0                # our pages open in it now (the persistent context's own first tab aside)
        self.used = time.monotonic()  # the last page of ours opened or closed
        self._asleep = _Asleep(self)
        self.step_page = None         # WO56: Poshmark's sign-in page opened for the owner's "show" (a human step)
        self.step_until = 0.0

    @property
    def ctx(self):
        """The context a turn uses: the browser's own — or, while it sleeps, the stand-in that reopens it."""
        return self._asleep if self.asleep else self._ctx

    @ctx.setter
    def ctx(self, value) -> None:
        self._ctx = value

    def _watch(self, ctx) -> None:
        self.alive = True
        self.pages, self.used = 0, time.monotonic()
        on = getattr(ctx, "on", None)
        if on is not None:
            try:
                on("close", lambda *_: self._closed(ctx))
                on("page", self._page)                    # WO54 §4: the idle clock counts our pages
            except Exception:  # noqa: BLE001 — a stand-in without events: the failures tell it
                pass

    def _closed(self, ctx) -> None:
        if ctx is self._ctx and not self.asleep:          # an old context's close after our own sleep is no loss
            self.lost("the browser closed")

    def _page(self, page) -> None:
        self.pages += 1
        self.used = time.monotonic()

        def gone(*_):
            self.pages = max(0, self.pages - 1)
            self.used = time.monotonic()
        try:
            page.on("close", gone)
        except Exception:  # noqa: BLE001 — a page without events: counted open until the next opening
            pass

    def lost(self, why: str = "") -> None:
        if self.alive and not self.asleep:
            self.alive = False
            self.why = str(why)
            self.db.log(None, "browser_lost", {"site": "poshmark", "why": str(why)[:200]})

    async def _close_quietly(self) -> None:
        for close in (getattr(self._ctx, "close", None), getattr(self.pw, "stop", None)):
            if close is None:
                continue
            try:
                await close()
            except Exception:  # noqa: BLE001 — closing a browser that is gone already
                pass

    def _sleep_reason(self) -> str | None:
        """WO54 §4: why to close it now, else None — never with one of our pages open in it."""
        if self.pages > 0:
            return None
        from thrift_agent import memory
        if tight := memory.squeeze("poshmark"):
            return f"short of memory: {tight}"
        if time.monotonic() - self.used >= IDLE_CLOSE:
            return f"nothing to do for {IDLE_CLOSE / 60:.0f} minutes"
        return None

    async def sleep(self, why: str) -> None:
        """Closed on purpose (WO54 §4): its context and Playwright stopped; `ctx` reopens it on the next page."""
        self.asleep, self.slept_why = True, str(why)
        await self._close_quietly()
        self._ctx, self.pw = None, None
        self.db.log(None, "browser_slept", {"site": "poshmark", "why": self.slept_why[:200]})

    async def wake(self):
        """The browser reopened for the page a turn wants (WO54 §4) — like the poster's first opening: no login check
        here (that job's own page meets a login wall), no line, no form check. A reopening that fails is a lost browser:
        the next turn's `ensure` reopens it with the back-off, and this job fails as before the form (nothing done)."""
        if not self.asleep and self._ctx is not None:
            return self._ctx
        try:
            self.pw, ctx = await self.opener(self.s.path("chrome_profile"), self.s["schedule"]["timezone"])
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            self.asleep, self.alive, self.why = False, False, f"reopening after '{self.slept_why}': {err}"
            self.db.log(None, "browser_relaunch_failed", {"site": "poshmark", "tries": self.tries, "error": err[:300]})
            raise
        self._ctx, self.asleep, self.opened = ctx, False, True
        self._watch(ctx)
        self.probed = time.monotonic()
        self.db.log(None, "browser_woke", {"site": "poshmark", "after": self.slept_why[:200]})
        return ctx

    async def ensure(self) -> bool:
        """The browser is there (reopened if it closed, the back-off permitting) — or asleep on purpose (WO54 §4: its
        stand-in reopens it on the next page; closed here after IDLE_CLOSE with none of our pages open). False: not
        now (paused after the third failed reopening — one line — and tried again at the back-off's pace)."""
        if self.asleep:
            return True
        if self.alive and self._ctx is not None:
            if why := self._sleep_reason():
                await self.sleep(why)
                return True
            if time.monotonic() - self.probed >= PROBE_EVERY:      # WO52 §4: alive even with nothing to post?
                self.probed = time.monotonic()
                try:
                    await self._ctx.cookies()
                except Exception as e:  # noqa: BLE001 — gone without saying so: reopened below
                    self.lost(f"probe: {type(e).__name__}: {e}")
            if self.alive:
                return True
        if time.monotonic() < self.next_try:
            return False
        first = not self.opened
        await self._close_quietly()
        try:
            self.pw, self.ctx = await self.opener(self.s.path("chrome_profile"), self.s["schedule"]["timezone"])
            self.opened = True
            self._watch(self.ctx)
            if not first and hasattr(self.poster, "check_account") and hasattr(self.ctx, "new_page"):
                page = await self.ctx.new_page()
                try:
                    await self.poster.check_account(page)   # the login, again: a closed browser may have lost it
                finally:
                    try:
                        await page.close()
                    except Exception:  # noqa: BLE001
                        pass
        except AccountBlocked as e:
            self.db.log(None, "browser_relaunched", {"site": "poshmark", "tries": self.tries, "login": str(e)[:200]})
            crosslist.block(self.db, "poshmark", str(e), e.page)
            self.tries = 0
            return True
        except Exception as e:  # noqa: BLE001 — the browser didn't come back: tried again later
            self.alive = False
            self.tries += 1
            self.next_try = time.monotonic() + RELAUNCH_WAITS[min(self.tries, len(RELAUNCH_WAITS) - 1)]
            err = f"{type(e).__name__}: {e}"
            self.db.log(None, "browser_relaunch_failed", {"site": "poshmark", "tries": self.tries, "error": err[:300]})
            if self.tries >= 3:
                health.pause(self.db, "poshmark", f"the browser couldn't be reopened: {err}", health.INFRA,
                             error=f"the browser couldn't be reopened ({err[:120]})")
            return False
        if not first:
            self.db.log(None, "browser_relaunched", {"site": "poshmark", "tries": self.tries, "why": self.why[:200]})
            if self.why == "the browser closed":                  # its own close event: quit on the Mac by hand
                runner.closed_line(self.db, "poshmark", "Poshmark's Chrome was closed on the Mac — reopened. Please "
                                                        "don't quit the Chrome windows on the Mac.")
            formcheck.request(self.db, "poshmark", "its browser was reopened")      # WO52 §3
        if self.tries >= 3 and (health.state(self.db, "poshmark") or {}).get("kind") == health.INFRA:
            health.resume(self.db, "poshmark", "the browser was reopened")
        self.tries = 0
        return True


async def _poshmark_worker(s, poster, dry, stage, halt, state, opener, takedowns) -> None:
    db = DB(s.path("db"))                              # this thread's own connection
    ps = {"poshmark": poster}
    marketplaces = ["poshmark", *crosslist.enabled(s)]
    browser = Browser(s, db, poster, opener)
    awake = power.Awake()
    failures = {"n": 0}
    reconciled = False
    # WO74 §8 4: Poshmark is read only through this browser (poshread), from any thread, on this worker's own loop
    poshread.install(asyncio.get_running_loop(), browser, db)
    if getattr(poster, "public_get", None) is None:
        poster.public_get = poshread.getter("read")
    try:
        poshpace.seed(db)                              # WO74: the Dec 7 restriction, recorded once (its trace)
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", f"poshpace.seed: {type(e).__name__}: {e}")
    try:
        while not halt.is_set():
            # WO54 §3: 8:30 – 2:00 PM no browser at all (its stop asked) — WO74 §8 1b: unless Poshmark's take-downs run
            if quiet_hold(s, db, "any", site="poshmark"):
                if signin_only(s, db) and (humansteps.pending(db, "poshmark") or browser.step_page is not None):
                    # WO69: the owner's "signin now" — Poshmark's sign-in window only, nothing else in this browser
                    if await browser.ensure():
                        await _poshmark_step(s, db, ps, browser)
                    state.idle("poshmark")
                    await _rest(halt, STEP_TURN)
                    continue
                if browser.alive:
                    await browser._close_quietly()
                    browser.lost("the quiet hours")        # opened again after them, its login checked
                state.idle("poshmark")
                await _rest(halt, IDLE)
                continue
            if not await browser.ensure():                 # WO51: a closed browser reopened before anything else
                await _rest(halt, IDLE)
                continue
            ctx = browser.ctx
            if not reconciled:
                await runner.reconcile_stale(s, db, ps, ctx)
                reconciled = True
            try:
                worked = await _poshmark_turn(s, db, ps, ctx, dry, stage, state, awake, failures, marketplaces,
                                              takedowns, browser)
            except Exception as e:  # noqa: BLE001 — a worker never dies of one bad turn
                if browser_closed(e):
                    browser.lost(f"{type(e).__name__}: {e}")
                else:
                    notify.say(f"❌ Poshmark worker: {type(e).__name__}: {e}")
                worked = False
                try:      # a listing this turn left 'posting' (live 2026-10-27: List This Item pressed, then 'database
                    #       is locked' while recording it) is looked for in the closet now — never posted again blind
                    if browser.alive and await runner.reconcile_stale(s, db, ps, ctx):
                        db.log(None, "posting_reconciled", {"after": f"{type(e).__name__}: {e}"[:200]})
                except Exception as e2:  # noqa: BLE001 — the poster's next start looks again
                    db.log(None, "error", f"reconcile after a failed turn: {type(e2).__name__}: {e2}")
            gap = next_gap(s["schedule"]) if worked else IDLE
            started = time.monotonic()
            if not worked:
                awake.hold(False)
            if not halt.is_set() and browser.alive and not poshpace.restricted(db):   # WO74 §8 6: no read then
                # WO38: the sold orders read between listings — on an idle turn or inside this pause, never longer
                waiting = functools.partial(_posh_waiting, s, db, dry)
                await _sweep(s, db, "poshmark",
                             lambda: orders.read_poshmark(browser.ctx, yield_to=waiting), gap if worked else None,
                             lost=browser.lost,
                             sale_read=lambda sale: orders.read_poshmark_sale(browser.ctx, sale))   # WO72
                await _rest(halt, gap - (time.monotonic() - started))
    finally:
        poshread.uninstall()
        awake.hold(False)
        state.idle("poshmark")
        browser.alive = False         # WO54 §1.8: the poster's own stop is no lost browser (no browser_lost event)
        await browser._close_quietly()


async def _poshmark_test(s, db, ps, ctx, test: str) -> bool:
    """WO51: a paused Poshmark's test run — its next item filled and left through Discard (a dry run, the row untouched).
    Passing resumes posting (one line); failing pauses it again, the wait doubled, no new line. The owner's request
    (`thrift resume`) sends the run's screenshot to the private chat. True when a test ran.
    WO54 rule 4 (live 2026-11-09 8:38: Poshmark's self-test re-tried the very snowsuit that had failed — ✗, next test
    11:31): the test runs on the CANARY (the form check's copy of an old item), never on the item that failed."""
    canary = formcheck.ensure_canary(s, db)
    job = (canary["id"], "poshmark", formcheck._render(canary), "publish") if canary is not None else None
    if job is None:
        job = runner.next_job(s, db, ["poshmark"], True)
        if job is not None and job[0] in health.deferred(db, "poshmark"):
            job = None                                 # never the item that just failed
    if job is None:
        if test == "resume":
            health.resume(db, "poshmark", "resumed by the owner (nothing to test)", force=True,
                          hours_open=can_post(s, 0, 0)[0])
        elif test == "dry":
            health.tested(db, "poshmark", True, "nothing to test")
            notify.say("🧪 Poshmark: nothing waiting to test — still paused")
        return False
    iid, mp, render, mode = job
    try:
        out = await ps["poshmark"].post(ctx, render, mode, True, s.path("failed") / "shots", stage="form")
    except AccountBlocked as e:
        crosslist.block(db, "poshmark", str(e), e.page)
        health.tested(db, "poshmark", False, str(e))
        return True
    except Exception as e:  # noqa: BLE001 — a test that couldn't run is a failed test
        out = Outcome("failed", error=f"{type(e).__name__}: {e}")
    ok = out.status not in ("failed", "skipped")      # a filled form, never published
    if test in ("resume", "dry"):
        notify.photo(Path(out.screenshot or ""), f"🧪 test run Poshmark ({iid}): {render.title} — ${render.price} "
                                                 f"[{out.status}]" + (f"\n{out.error}" if out.error else "")
                                                 + (f"\n{out.note}" if out.note else ""))
    if not ok and canary is None:
        health.defer(db, "poshmark", iid)
    if canary is not None:
        formcheck._unsync(db, iid)                     # thrift-api never hears of the canary
    health.tested(db, "poshmark", ok, out.error, hours_open=can_post(s, 0, 0)[0])
    return True


STEP_SHOW_FOR = humansteps.SHOW_FOR   # WO56/WO69: Poshmark's human-step page in front this long at most ("show")
STEP_IN_USE = 300.0                   # WO69: ... and this much longer each time it still has her focus at the end
STEP_TURN = 5.0                       # WO69: "signin now": the step's page looked at this often

# WO69: the step page's title kept as "Poshmark — sign in here · <the page's own>" across its navigations
_TITLE_JS = """(prefix) => { const fix = () => { try { if (!document.title.startsWith(prefix))
  document.title = prefix + document.title; } catch (e) {} }; fix(); setInterval(fix, 1000); }"""
_SCREEN_JS = "() => [screen.availLeft || 0, screen.availTop || 0, screen.availWidth || 0, screen.availHeight || 0]"
_FOCUS_JS = "() => ({visible: document.visibilityState === 'visible', focused: document.hasFocus()})"


async def _step_front(page, title: str, place: int, of: int) -> dict:
    """WO69: Poshmark's sign-in window usable on the Mac's screen: titled, full size (side by side with another
    site's), in front. Returns what the page itself says: {"focused", "visible"} (None when it can't tell)."""
    try:
        await page.evaluate(f"({_TITLE_JS})({json.dumps(title + ' · ', ensure_ascii=False)})")
    except Exception:  # noqa: BLE001 — the title is a help, not a need
        pass
    try:
        scr = await page.evaluate(_SCREEN_JS)
        if isinstance(scr, list) and len(scr) == 4 and scr[2] and scr[3]:
            cdp = await page.context.new_cdp_session(page)
            win = await cdp.send("Browser.getWindowForTarget")
            wid = win["windowId"]
            await cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
            await cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": humansteps.bounds(scr, place, of)})
            try:
                await cdp.detach()
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001 — its size is a help: it still comes to the front
        pass
    await page.bring_to_front()
    try:
        got = await page.evaluate(_FOCUS_JS)
    except Exception:  # noqa: BLE001
        got = None
    got = got if isinstance(got, dict) else {}
    return {"focused": got.get("focused"), "visible": got.get("visible")}


def _step_shot(s, db) -> Path:
    try:
        d = s.path("failed") / "shots"
    except Exception:  # noqa: BLE001 — a test's settings: beside the database
        d = Path(getattr(db, "path", ".")).parent / "shots"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"poshmark-human-step-{datetime.now():%Y%m%d-%H%M%S}.png"


async def _signed_in(ps, browser) -> bool | None:
    """WO69: Poshmark's own word on the sign-in — its closet opens in the poster's profile (check_account) — on a
    page of its own. None when it can't be asked (the self-test decides)."""
    poster = ps.get("poshmark")
    if not hasattr(poster, "check_account"):
        return None
    page = await browser.ctx.new_page()
    try:
        await poster.check_account(page)
        return True
    except AccountBlocked:
        return False
    finally:
        try:
            await page.close()
        except Exception:  # noqa: BLE001
            pass


async def _poshmark_step(s, db, ps, browser) -> None:
    """WO56: a human step on Poshmark — its sign-in page or a CAPTCHA, in Poshmark's own browser (the agent never types
    a password and never solves a CAPTCHA). The owner's "show" opens Poshmark's sign-in page (a CAPTCHA: the closet page,
    where the poster met it) in that browser and brings it to the front for STEP_SHOW_FOR (WO69: titled "Poshmark —
    sign in here", full size or side by side with Vinted's, its reading and picture for the one answer); once it shows
    neither the sign-in nor a CAPTCHA, Poshmark's own closet is asked (WO69: signed in → the step clears at once, "✅
    Poshmark back"; else the self-test). The page is closed when clear, or after its time unless it still has her
    focus. Never raises."""
    from thrift_agent.post import poshmark as posh
    page = browser.step_page
    taking = False
    try:
        if humansteps.take_show(db, ["poshmark"]):
            taking = True
            kind = humansteps.pending(db, "poshmark").get("kind")
            title = humansteps.title("poshmark", kind)
            fresh = page is None or page.is_closed()
            if fresh:
                poster = ps.get("poshmark")
                base = getattr(poster, "base_url", None) or "https://poshmark.com"
                user = getattr(poster, "username", "")
                login = kind == "login" or not user
                page = await browser.ctx.new_page()          # a sign-in: its page; a CAPTCHA: where the poster met it
                add = getattr(page, "add_init_script", None)
                if add is not None:
                    try:
                        await add(script=f"({_TITLE_JS})({json.dumps(title + ' · ', ensure_ascii=False)})")
                    except Exception:  # noqa: BLE001
                        pass
                await page.goto(f"{base}/login" if login else f"{base}/closet/{user}")
            place, of = humansteps.slot(db, "poshmark")
            seen = await _step_front(page, title, place, of)
            browser.step_page, browser.step_until = page, time.monotonic() + STEP_SHOW_FOR
            humansteps.shown(db, "poshmark")
            shot = None
            if hasattr(page, "screenshot"):
                try:
                    shot = _step_shot(s, db)
                    await page.screenshot(path=str(shot))
                except Exception:  # noqa: BLE001 — the answer goes without its picture
                    shot = None
            taking = False
            humansteps.show_result(db, "poshmark", ok=True, focused=seen["focused"], state=seen["visible"],
                                   shot=shot, url=getattr(page, "url", None), fresh=fresh)
        if page is None:
            humansteps.confirm_show(db)                    # a request another site answers late: its time is up?
            return
        if page.is_closed():
            browser.step_page = None
            return
        clear = "/login" not in (page.url or "") and not await posh.SEL["captcha"](page).count()
        if clear and humansteps.pending(db, "poshmark"):
            if await _signed_in(ps, browser):
                humansteps.clear(db, "poshmark", "signed in: Poshmark's closet opens")
            else:
                humansteps.recheck(db, "poshmark")     # the self-test now (it says the one ✅ line)
        done = clear or not humansteps.pending(db, "poshmark")
        if not done and time.monotonic() >= browser.step_until:
            try:
                using = bool((await page.evaluate(_FOCUS_JS) or {}).get("focused"))
            except Exception:  # noqa: BLE001
                using = False
            if using:                                  # WO69: she is at it — never taken away under her hands
                browser.step_until = time.monotonic() + STEP_IN_USE
            else:
                done = True
        if done:
            browser.step_page = None
            await page.close()
        humansteps.confirm_show(db)
    except Exception as e:  # noqa: BLE001 — the step waits; the turn goes on
        db.log(None, "human_step_show_failed", {"site": "poshmark", "error": f"{type(e).__name__}: {e}"[:300]})
        if taking:
            humansteps.show_result(db, "poshmark", ok=False, why=f"Poshmark's browser: {type(e).__name__}"[:120])
        if browser_closed(e):
            browser.lost(f"{type(e).__name__}: {e}")


async def _poshmark_turn(s, db, ps, ctx, dry, stage, state, awake, failures, marketplaces, takedowns,
                         browser=None) -> bool:
    """One Poshmark turn: requests, take-downs, a listing being verified, then one listing. True when it listed (or
    tried to). WO56: first a human step's page for the owner's "show" (`_poshmark_step`)."""
    if browser is not None and (browser.step_page is not None or humansteps.pending(db, "poshmark")):
        await _poshmark_step(s, db, ps, browser)
    if poshpace.restricted(db):
        # WO74 §8 6: a restriction is one event — nothing on Poshmark while it lasts (no request, take-down, listing,
        # edit, check or read) but ONE look at the closet a day (or asked: `thrift posh-look`) to see it lifted
        if not quiet_hold(s, db) and poshpace.look_due(db):
            from thrift_agent import reconcile
            state.set("poshmark", "restriction look")
            try:
                await reconcile.look(s, db, ps)
            finally:
                state.set("poshmark", None)
            return True
        state.idle("poshmark")
        return False
    if not quiet_hold(s, db):                          # WO54 §3: no request starts in the quiet hours (from 8:20)
        await runner.serve_requests(s, db, ps, ctx)
    if takedowns is not None and may_take_down(s, db, "poshmark") and await takedowns("poshmark", ps["poshmark"], db, ctx):
        return True
    if takedowns is not None and not dry and may_take_down(s, db, "poshmark") and not quiet_hold(s, db) \
            and poshpace.may_change(db, "relist") is None \
            and await relist_turn(s, db, "poshmark", ps["poshmark"], ctx):     # 2026-11-11: a cancelled sale's item
        poshpace.changed(db, "relist")                 # WO74 §8 4: a change — 9 AM–9 PM, 2–6 minutes apart
        return True
    # WO53 §2: a publish being verified, looked at by Poshmark's own public pages on its schedule — quietly, any hour,
    # also while Poshmark is paused (plain reads: nothing opened in the browser, nothing clicked)
    if not dry and not quiet_hold(s, db) and await runner.recheck_unconfirmed(s, db, ps, "poshmark", ctx):
        return True
    if (not quiet_hold(s, db) and (why := formcheck.due(s, db, "poshmark")) and not runner._paused(db)
            and not s.flag_set("PAUSE")):
        state.set("poshmark", "form check")       # WO52 §3: the canary's form filled and left — never published
        try:
            await formcheck.run_poshmark(s, db, ps["poshmark"], ctx, why)
        finally:
            state.set("poshmark", None)
        return True
    if crosslist.blocked(db, "poshmark"):
        test = health.test_due(db, "poshmark")
        if test and not runner._paused(db) and not s.flag_set("PAUSE") and not quiet_hold(s, db):
            state.set("poshmark", "test")
            try:
                return await _poshmark_test(s, db, ps, ctx, test)
            finally:
                state.set("poshmark", None)
        state.idle("poshmark")
        return False
    hour_ago, midnight = windows(tz=s["schedule"]["timezone"])
    ok, why_not = can_post(s, db.listed_since(hour_ago, "poshmark"), db.listed_since(midnight, "poshmark"))
    tonight = not ok and outside_hours(why_not)        # WO53 rule 6: an item live elsewhere is finished the same night
    hold = s.flag_set("HOLD_UNSHIPPED")
    if not dry:
        runner._tell_held(s, db, ["poshmark"])
    job = (runner.next_job(s, db, ["poshmark"], dry, allow_publish=not hold, live_elsewhere=tonight)
           if ok or tonight else None)
    if job is not None and (runner._paused(db) or quiet_hold(s, db)):   # WO54 §3: no listing starts from 8:20
        job = None
    if job is not None and not dry and poshpace.may_change(db, "list") is not None:
        job = None                    # WO74 §8 4: a new listing is a change — 9 AM–9 PM, 2–6 minutes after the last
    if job is not None and not memory.may_start(db, "poshmark")[0]:
        job = None                    # WO54 §4: at memory pressure no NEW listing (edits, take-downs go on)
    if job is None:
        # WO74 §8 4: each is a change (an edit, a price cut, the weekly brand look's form) — 9 AM–9 PM, 2–6 minutes
        # apart, edits at most 10 a day; WO74 §8 5: no 30-day delete-and-relist on Poshmark (relistcycle)
        for kind, work in (("edit", lambda: listing_edit(s, db, "poshmark", ps["poshmark"], ctx, marketplaces, dry)),
                           ("price", lambda: price_drop(s, db, "poshmark", ps["poshmark"], ctx, marketplaces, dry)),
                           ("relist", lambda: cycle_turn(s, db, "poshmark", ps["poshmark"], ctx, dry)),
                           ("look", lambda: brand_recheck(s, db, ps["poshmark"], ctx, dry))):
            if not dry and poshpace.may_change(db, kind) is not None:
                continue
            if await work():
                if not dry:
                    poshpace.changed(db, kind)
                return True
        state.idle("poshmark")
        return False
    iid, mp, render, mode = job
    ps[mp].held = runner.held_by_others(db, iid, mp)
    if (crosslist.unconf_state(db, iid, mp) or {}).get("stage") == "retry" and not dry:
        # WO53 rule 3: proven absent once — one last look by Poshmark's own data right before List is pressed again
        if not await runner.last_look(s, db, ps, ctx, iid, mp, render):
            return True
    await settle_after_wake(db, "poshmark")
    if not db.claim_listing(iid, mp):
        return True
    if not dry:
        poshpace.changed(db, "list")                  # WO74 §8 4: the next change 2–6 minutes from now
    state.set("poshmark", iid)
    awake.hold(True)
    t0, m0, k0 = time.time(), time.monotonic(), power.last_wake()
    try:
        out = await ps[mp].post(ctx, render, mode, dry, s.path("failed") / "shots", stage=stage)
    except AccountBlocked as e:                       # this site alone pauses; the others go on
        row = db.listing(iid, mp)
        db.upsert_listing(iid, mp, status="queued", error=str(e), attempts=max(0, ((row["attempts"] if row else 1) or 1) - 1))
        crosslist.block(db, mp, str(e), e.page, getattr(e, "shot", None))
        state.set("poshmark", None)
        return True
    except Exception as e:  # noqa: BLE001 — before the form: nothing submitted; never about the item (WO51)
        err = f"{type(e).__name__}: {e}"
        if browser is not None and browser_closed(err):
            browser.lost(err)
        kind = health.kind_of(err)
        health.non_item(db, mp, iid, err, health.INFRA if kind == health.ITEM else kind)
        state.set("poshmark", None)
        return True
    seconds, slept = time.monotonic() - m0, power.slept_since(t0, k0, m0)
    requeued = False
    if slept:
        out, requeued = await runner.after_sleep(db, ps, ctx, iid, mp, render, out, t0)
    if not requeued and out.status == "failed" and not out.clicked:
        kind = health.kind_of(out.error)
        if browser is not None and browser_closed(out.error):
            browser.lost(out.error)                   # reopened before the next turn; the same item goes again
        if kind != health.ITEM and health.non_item(db, mp, iid, out.error, kind, shot=out.screenshot) != "item":
            db.log(iid, "post_failed", {"mp": mp, "error": out.error, "shot": out.screenshot, "kind": kind,
                                        "note": out.note, "seconds": round(seconds, 1)})
            state.set("poshmark", None)
            return True
    if not requeued:
        runner.record_outcome(db, iid, mp, render, out, marketplaces, stage,
                              bool(s.get("poster.notify_dry_runs", False)), seconds=seconds, slept=slept, s=s,
                              announce=False)
        maybe_announce(s, db, iid)
        # WO53 rule 4: a publish being verified is no failure — it never counts toward a pause (live 2026-11-08: three
        # live listings paused Poshmark as "3 listings in a row failed … nothing was published")
        verifying = out.status == "failed" and out.clicked and not out.url
        if out.status == "failed" and not verifying and not out.clicked:
            # WO54 rule 4 (live 2026-11-09: one item's size quirk paused Poshmark for all 20): only DIFFERENT items
            # failing in a row pause the site; the same item failing twice is set aside (crosslist.retry_failed)
            health.brake(db, mp, iid, out.error, limit=int(s.get("poster.max_consecutive_failures", 3)))
        if out.status == "posted":
            health.worked(db, mp, iid)
            crosslist.set_unconf(db, iid, mp, stage=None)
    state.set("poshmark", None)
    return True


# ---------------------------------------------------------------- Depop and Vinted

async def _cross_worker(s, db, ps, mp, dry, stop, state, awake, takedowns) -> None:
    while not stop.is_set():
        try:
            worked = await _cross_turn(s, db, ps, mp, dry, state, awake, takedowns)
        except Exception as e:  # noqa: BLE001 — a worker never dies of one bad turn
            notify.say(f"❌ {crosslist.LABEL[mp]} worker: {type(e).__name__}: {e}")
            state.set(mp, None)
            worked = False
        gap = crosslist.listing_gap(s, mp) if worked else IDLE                # Depop / Vinted: 30–90 s (the owner)
        started = time.monotonic()
        if not stop.is_set() and hasattr(ps[mp], "_job"):
            # WO38: the sold orders read between listings (the extension's "orders" job, its own window)
            await _sweep(s, db, mp, functools.partial(orders.read_extension, ps[mp], mp), gap if worked else None,
                         ps[mp], sale_read=functools.partial(orders.read_extension_sale, ps[mp], mp, db=db))  # WO72
        await _rest(stop, gap - (time.monotonic() - started))


AWAKE_GRACE = 45    # seconds after the Mac wakes before the first listing (live 2026-10-20, the leggings on Depop: the
#                     job began 20 s after the wake, the network still coming up — 0 of 2 photos showed in 110 s)


async def settle_after_wake(db, mp: str, now: float | None = None) -> float:
    """A listing started right after a wake meets a network still coming up (Wi-Fi, the VPN, DNS — the worker's own
    Telegram poll failed with a DNS error at the same moment). The first job after a wake waits until AWAKE_GRACE
    seconds have passed since it. Returns the seconds waited."""
    woke = power.last_wake()
    now = now if now is not None else time.time()
    if woke is None or now - woke >= AWAKE_GRACE or now < woke:
        return 0.0
    wait = AWAKE_GRACE - (now - woke)
    db.log(None, "awake_grace", {"mp": mp, "seconds": round(wait, 1)})
    await asyncio.sleep(wait)
    return wait


async def _cross_test(s, db, ps, mp: str, test: str) -> bool:
    """WO51: a paused Depop / Vinted's test run — its next item filled, never published, the row untouched (a dry run
    as `thrift crosslist --dry-run` makes). Passing resumes posting (one line); failing pauses it again, the wait
    doubled, no new line; an item that can't be mapped is no verdict (the next one is tried next turn). The owner's
    request (`thrift resume`) sends the run's screenshot and fields to the private chat. True when a test ran.
    WO54 rule 4: on the CANARY, never on the item that failed (the next waiting item only when there is no canary)."""
    canary = formcheck.ensure_canary(s, db)
    job = (canary["id"],) if canary is not None else crosslist.next_job(s, db, mps=[mp], paused_too=True)
    if job is not None and canary is None and job[0] in health.deferred(db, mp):
        job = None                                     # never the item that just failed
    if job is None:
        if test == "resume":
            health.resume(db, mp, "resumed by the owner (nothing to test)", force=True,
                          hours_open=can_post(s, 0, 0)[0])
        elif test == "dry":
            health.tested(db, mp, True, "nothing to test")
            notify.say(f"🧪 {crosslist.LABEL[mp]}: nothing waiting to test — still paused")
        return False
    iid = job[0]
    out = await runner.run_cross(s, db, ps, None, iid, mp, dry=True, request=True, quiet=test == "auto")
    if canary is not None:
        formcheck._unsync(db, iid)
    if out is None or out.status == "skipped":
        if canary is None:
            health.defer(db, mp, iid)              # no verdict on the site: another item next time
        else:
            health.tested(db, mp, False, f"the canary couldn't be tested ({getattr(out, 'error', None)})")
        return True
    ok = out.status not in ("failed", "skipped")      # a filled form, never published
    if not ok and canary is None:
        health.defer(db, mp, iid)
    health.tested(db, mp, ok, out.error, hours_open=can_post(s, 0, 0)[0])
    return True


async def _cross_turn(s, db, ps, mp, dry, state, awake, takedowns) -> bool:
    """One Depop / Vinted turn: take-downs, then one listing. True when it listed (or tried to)."""
    poster = ps[mp]
    reachable = getattr(poster, "available", lambda: True)()
    if takedowns is not None and reachable and may_take_down(s, db, mp) and await takedowns(mp, poster, db, None):
        return True
    if posh_takedown_first(s, db):
        state.idle(mp)                                 # WO74 §8 1a: a sale's Poshmark take-down goes first
        return False
    if (takedowns is not None and reachable and not dry and may_take_down(s, db, mp) and not quiet_hold(s, db)
            and await relist_turn(s, db, mp, poster, None)):               # 2026-11-11: a cancelled sale's item
        return True
    # WO35 §4: an unconfirmed publish looked for again by the site's own data (quiet; any hour, never with the lid
    # closed or the site stopped by what it showed — a read runs on a site stopped by our own failures in a row:
    # live 2026-10-20 the refused Tory Burch's re-check never ran behind the brake)
    if (reachable and may_take_down(s, db, mp) and not crosslist.account_blocked(db, mp) and not quiet_hold(s, db)
            and await runner.recheck_unconfirmed(s, db, ps, mp)):
        return True
    if (reachable and not dry and not crosslist.blocked(db, mp) and not runner._paused(db)
            and await listing_edit(s, db, mp, poster, None, list(ps), dry)):   # WO43: the owner's edit, any hour
        return True
    hours_ok, why_not = can_post(s, 0, 0)
    tonight = not hours_ok and outside_hours(why_not)   # WO53 rule 6: an item live elsewhere is finished the same night
    if (reachable and not runner._paused(db) and not s.flag_set("PAUSE") and not crosslist.account_blocked(db, mp)
            and not quiet_hold(s, db) and (why := formcheck.due(s, db, mp))):
        state.set(mp, "form check")               # WO52 §3: the canary's form filled and left — never published
        try:
            await formcheck.run_cross(s, db, ps, mp, why)
        finally:
            state.set(mp, None)
        return True
    if (crosslist.blocked(db, mp) and reachable and not dry and not runner._paused(db) and not s.flag_set("PAUSE")
            and not quiet_hold(s, db) and (test := health.test_due(db, mp)) and not humansteps.watching(db, mp)):
        # (WO56: a human step's page held and read every 10 s decides by itself — no test run opens another page)
        state.set(mp, "test")                     # WO51: a paused site's test run — its next item, never published
        try:
            return await _cross_test(s, db, ps, mp, test)
        finally:
            state.set(mp, None)
    if (dry or not reachable or not (hours_ok or tonight) or crosslist.blocked(db, mp) or runner._paused(db)
            or quiet_hold(s, db)):                     # WO54 §3: no listing starts from 8:20
        state.idle(mp)
        return False
    job = crosslist.next_job(s, db, mps=[mp], live_elsewhere=not hours_ok)
    if job is not None and not memory.may_start(db, mp)[0]:
        job = None                    # WO54 §4: at memory pressure no NEW listing (edits, take-downs go on)
    if job is None:
        if (await listing_edit(s, db, mp, poster, None, list(ps), dry)            # edits: any hour
                or await price_drop(s, db, mp, poster, None, list(ps), dry)        # drops: their own hours check
                or await cycle_turn(s, db, mp, poster, None, dry)):                # WO71: the 30-day relist
            return True
        state.idle(mp)
        return False
    iid = job[0]
    await settle_after_wake(db, mp)
    state.set(mp, iid)
    awake.hold(True)
    try:
        await runner.run_cross(s, db, ps, None, iid, mp, dry=not crosslist.live(s, mp), hold=s.flag_set("HOLD_UNSHIPPED"))
    finally:
        state.set(mp, None)
    maybe_announce(s, db, iid)
    return True


# ---------------------------------------------------------------- WO38: the sold orders, between listings

async def _sweep(s, db, site: str, read, gap: float | None, poster=None, lost=None, sale_read=None) -> None:
    """The site's order sweep when due (orders.maybe_sweep: on an idle turn, or inside a pause after a listing that
    leaves room for it) — never the worker's end. `lost`: told when the sweep found the browser closed (WO51: live
    2026-10-28 → 11-01, Poshmark's sweep failed every 30 minutes on a closed browser and nobody heard). WO72: then the
    site's per-sale reads (`sale_read(sale)`: one open sale's own page) on the same terms."""
    if quiet_hold(s, db):                            # WO54 §3: no order sweep starts in the quiet hours (from 8:20)
        return
    try:
        await orders.maybe_sweep(s, db, site, read, gap, poster)
    except Exception as e:  # noqa: BLE001 — logged; the sweep comes back next time
        db.log(None, "orders_failed", {"site": site, "error": f"{type(e).__name__}: {e}"[:300]})
        from thrift_agent import jobs
        jobs.failed(db, f"order_sweep:{site}", f"{type(e).__name__}: {e}")          # WO52 §4
        if lost is not None and browser_closed(e):
            lost(f"{type(e).__name__}: {e}")
    if sale_read is not None:
        await _sale_reads(s, db, site, sale_read, gap, poster, lost)


async def _sale_reads(s, db, site: str, sale_read, gap: float | None, poster=None, lost=None) -> None:
    """WO72: the site's per-sale reads (salestatus.turn — one sale's own page at a time, paced): only on an idle turn
    or inside a pause with room for it, never with PAUSE, the lid closed, a sign-in / CAPTCHA page on the site or its
    extension away; one site's read at a time (the sweeps' lock). Never the worker's end."""
    if not orders.enabled(s) or (gap is not None and gap < orders.BUDGET) or runner._paused(db) or power.lid_closed():
        return
    if crosslist.account_blocked(db, site) or (poster is not None and not getattr(poster, "available", lambda: True)()):
        return
    if not orders.SWEEP_LOCK.acquire(blocking=False):
        return
    try:
        await salestatus.turn(s, db, site, sale_read)
    except orders.Stopped as e:
        orders.stop_today(db, site, e.page)
    except Exception as e:  # noqa: BLE001 — logged; the next idle turn goes on with the run
        db.log(None, "sale_reads_failed", {"site": site, "error": f"{type(e).__name__}: {e}"[:300]})
        if lost is not None and browser_closed(e):
            lost(f"{type(e).__name__}: {e}")
    finally:
        orders.SWEEP_LOCK.release()


def _posh_waiting(s, db, dry) -> bool:
    """A Poshmark take-down or listing that could start now: the sweep steps aside for it. WO74 7e (live 2026-11-09
    8:03–9:47 AM: the order list loaded and left every 20 s, 154 times): a listing the turn wouldn't start — Poshmark
    paused (`crosslist.blocked`), or HOLD_UNSHIPPED holding a publish — is no reason to step aside."""
    if sales.pending(db, "poshmark"):
        return True
    if crosslist.blocked(db, "poshmark"):
        return False
    hour_ago, midnight = windows(tz=s["schedule"]["timezone"])
    ok, _ = can_post(s, db.listed_since(hour_ago, "poshmark"), db.listed_since(midnight, "poshmark"))
    return ok and runner.next_job(s, db, ["poshmark"], dry, allow_publish=not s.flag_set("HOLD_UNSHIPPED")) is not None


# ---------------------------------------------------------------- shared duties

SIGNIN_GIVE_UP = 1800.0      # WO69: "signin now" with no sign-in for this long (s): the windows close until 2:00 PM


def signin_tick(s: Settings, db: DB, now: datetime | None = None) -> str | None:
    """WO69, the poster inside the owner's "signin now": the one answer's time-out (confirm_show), and its end — no
    step pending any more (the ✅ lines said it), or SIGNIN_GIVE_UP without a sign-in (ONE line) — after which the
    quiet hours are whole again (the poster asks for its own stop). Returns why it ended, else None."""
    from thrift_agent import quiet
    t = now or datetime.now(timezone.utc)
    humansteps.confirm_show(db, at=t)
    if not humansteps.pending(db):
        return "cleared" if quiet.end_signin(db, "no human step left") else None
    o = loads(db.kv_get(quiet.OVERRIDE)) or {}
    try:
        began = datetime.fromisoformat(str(o.get("at")))
    except (TypeError, ValueError):
        began = t
    began = began if began.tzinfo else began.replace(tzinfo=timezone.utc)
    if (t - began).total_seconds() < SIGNIN_GIVE_UP:
        return None
    left = sorted(humansteps.pending(db), key=humansteps._order)
    back = quiet.clock(quiet.resume_at(t) or t)
    notify.ops(humansteps.signin_closed_text(left, back), step=True)   # said while "signin now" still holds
    quiet.end_signin(db, "30 minutes without a sign-in")
    return "gave up"


async def _housekeeping(s, db, ps, cross, dry, stop, state, sites, until_idle) -> None:
    beat_live = not dry
    planned = None
    worker = alerts.WorkerCheck() if s.is_prod else None    # WO49: the worker watched from outside its process
    try:
        sales.repair_gone(db)                               # WO49: rows a "gone already" take-down left 'posted'
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", f"repair_gone: {type(e).__name__}: {e}")
    while not stop.is_set():
        if quiet_hold(s, db, "any"):                         # WO54 §3: 8:30 – 2:00 PM nothing at all (its stop asked)
            try:                                             # WO74 §8 1b: Poshmark's take-downs run: thrift-api told
                from thrift_agent import quiet, quietctl
                if (sites := quietctl.quiet_takedown_sites(db)) and quiet.is_quiet(None, db):
                    sales.quiet_beat(db, sites, power.lid_closed())      # this thread's connection: no to_thread
            except Exception as e:  # noqa: BLE001
                db.log(None, "error", f"quiet beat: {type(e).__name__}: {e}")
            if signin_only(s, db):                           # WO69: "signin now" — its own end, nothing else
                try:
                    signin_tick(s, db)
                except Exception as e:  # noqa: BLE001
                    db.log(None, "error", f"signin tick: {type(e).__name__}: {e}")
            if until_idle and state.all_idle(sites):         # (the tests' end: nothing can start now)
                stop.set()
                return
            await _rest(stop, min(HOUSEKEEPING, 15.0) if signin_only(s, db) else HOUSEKEEPING)
            continue
        try:
            if worker is not None:
                worker.tick(db, power.lid_closed())
            daily.poster_beat(db, pid=os.getpid(), live=beat_live, busy=state.first_busy(), next_at=None,
                              paused=runner._paused(db), stopped=None)
            if cross:
                crosslist.new_window(s, db)
                crosslist.retry_failed(s, db, at=datetime.now(timezone.utc))   # WO51: an item failure, 30 min later
                if not dry:
                    feed(s, db)
                if not runner._paused(db) and not quiet_hold(s, db):     # WO54 §3: no request starts from 8:20
                    await runner.serve_cross_requests(s, db, ps, None)
                    if asked := runner.refresh.take_requests(db):
                        await runner._refresh(s, db, None, asked)
                if not quiet_hold(s, db):
                    await runner.serve_requests(s, db, {mp: ps[mp] for mp in cross}, None)
            if "ebay" in ps and not quiet_hold(s, db):       # WO57: eBay's consent, the backfill's next item, the
                from thrift_agent.ebay import duties        #   fee file's age (never from 8:20: quiet_hold)
                duties.tick(s, db, ps, dry=dry or not crosslist.live(s, "ebay"))
                if not dry and duties.reconcile_due(db, time.time()):     # its records against eBay's own listings
                    await duties.reconcile(s, db, ps)
            for iid in crosslist.waiting_lines(db, s):       # WO54: cards due, and open cards whose state changed
                maybe_announce(s, db, iid)
            if not dry and s.get("price_drop.enabled", True):  # WO41: the stages that fell due; the day's one line
                if planned is None or time.monotonic() - planned >= PLAN_EVERY:
                    from thrift_agent import relistcycle as cycle        # WO71: the cut waits for the cycle's switch
                    pricedrop.plan(db, hold=not cycle.cuts_on(s))
                    planned = time.monotonic()
                    from thrift_agent import jobs
                    jobs.ok(db, "price_drops")                # WO52 §4
                    if not quiet_hold(s, db):                 # WO71: today's items of the 30-day relist started
                        from thrift_agent import relistcycle
                        relistcycle.plan(s, db)
                pricedrop.announce(s, db)
                if not quiet_hold(s, db):
                    from thrift_agent import relistcycle
                    try:                                      # WO71's brake: off 2 h after a delete / 2 failed a day
                        relistcycle.guard(s, db)
                    except Exception as e:  # noqa: BLE001 — each site's turn asks it again before any delete
                        db.log(None, "relist_brake_failed", f"{type(e).__name__}: {e}"[:200])
                    relistcycle.announce(s, db)               # WO71: the day's ONE "♻️ Fresh listings" line
                    try:                                      # Alex, 2026-11-29: the speed-up's line every 2 hours
                        relistcycle.progress(s, db)
                    except Exception as e:  # noqa: BLE001 — a line, never the housekeeping's end
                        db.log(None, "relist_progress_failed", f"{type(e).__name__}: {e}"[:200])
            if not dry and cross and not quiet_hold(s, db):  # WO73: her own listings' items let in, followed, the
                from thrift_agent import imports            #   day's line (after "go" and the relist speed-up)
                imports.tick(s, db)
            if (not dry and photocheck.due(db) and not runner._paused(db) and not quiet_hold(s, db)   # WO45 §6, WO54
                    and not any(sales.first_waits(db, mp) for mp in cross)):    # 2026-11-28: a sale's take-downs first
                await photocheck.run(s, db, ps)
            if (not dry and isinstance(ps.get("poshmark"), runner.PoshmarkPoster)   # WO53 §7: the closet vs our records
                    and not quiet_hold(s, db)):                                    # WO54 §3: not from 8:20
                from thrift_agent import reconcile
                if reconcile.due(db, time.time()):
                    try:
                        await reconcile.run(s, db, ps)
                    except Exception as e:  # noqa: BLE001 — logged; the next half hour tries again
                        db.log(None, "reconcile_failed", f"{type(e).__name__}: {e}")
            if not dry:                                       # WO52 §4/§5: jobs alive, one alarm per blocked site
                from thrift_agent import alarm, jobs, memory
                jobs.check(db)
                alarm.tick(db, hours_open=can_post(s, 0, 0)[0])
                humansteps.tick(db, s=s)                      # WO56: "later" / "done", the reminders (12 h, 2:05 PM)
                humansteps.backlog_tick(db)                   # WO69: ONE line once a sign-in's backlog is through
                humansteps.confirm_show(db)                   # WO69: a "show" whose windows answered late
                if not quiet_hold(s, db):                     # WO54 §3: no Chrome restart from 8:20
                    memory.tick(s, db, idle=state.all_idle(sites) and not runner._paused(db))   # WO52 §7
            if until_idle and state.all_idle(sites) and _nothing_left(s, db, sites, dry):
                stop.set()
                return
        except Exception as e:  # noqa: BLE001 — never the poster's end
            notify.say(f"❌ poster housekeeping: {type(e).__name__}: {e}")
        await _rest(stop, HOUSEKEEPING)


def _nothing_left(s, db, sites, dry) -> bool:
    """No row any worker could still take now (the test runs' end): a site stopped for the window takes none."""
    if quiet_hold(s, db):                            # WO54 §3: from 8:20 nothing can be taken
        return True
    if not dry and any(pricedrop.due_rows(db, m) and pricedrop.may_drop(s, db, m, dry) for m in sites):
        return False
    if ("poshmark" in sites and not crosslist.blocked(db, "poshmark")
            and runner.next_job(s, db, ["poshmark"], dry) is not None):
        return False
    return dry or crosslist.next_job(s, db, mps=[m for m in sites if m != "poshmark"]) is None


def shots_dir(s: Settings) -> Path:
    return s.path("failed") / "shots"
