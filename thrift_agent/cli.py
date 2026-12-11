"""`thrift` command. Dev on Windows: init, process, confirm, eval, status. Prod on the Mac: run, poster."""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import typer
from dotenv import load_dotenv
from rich import print
from rich.markup import escape
from rich.table import Table

from thrift_agent import alerts, approve, cleanup, config, daily, notify, photomem, pipeline, power, runlock, shares, uploads
from thrift_agent.config import settings
from thrift_agent.db import DB, loads

app = typer.Typer(no_args_is_help=True, add_completion=False)
telegram_app = typer.Typer(help="Telegram bot helpers: setup (find the ids for .env) and test (send a message).")
app.add_typer(telegram_app, name="telegram")
from thrift_agent.ebay import cli as _ebay_cli  # noqa: E402 — WO57: `thrift ebay …`, the fourth site's own commands

app.add_typer(_ebay_cli.app, name="ebay")


@app.callback()
def _startup() -> None:
    """Load .env once, before any command runs. Commands that never call settings() (telegram setup) used to read
    os.environ cold and report the token missing although .env had it. Exported variables still win (no override)."""
    load_dotenv(config.ENV_FILE)
RESEND_CHECK_SECONDS = 3600      # how often the worker looks for batches/items waiting longer than resend_after_hours
WORKER_LOCK = "worker.lock"      # next to the DB: one `thrift run` per machine (runlock)
SCAN_KEY = alerts.SCAN_DONE      # kv: when the worker last finished looking at the inbox (deploy checks it moves)


def _db() -> DB:
    return DB(settings().path("db"))


@app.command()
def init() -> None:
    """Create folders and the state DB."""
    s = settings()
    s.ensure_dirs()
    _db()
    print(f"[green]ok[/] role={s['machine_role']} inbox={s.path('inbox')}")


IMPORTS_A_TICK = 2      # WO73: items made from her own Poshmark listings processed a tick (they come after hers)


def _tick(s, db) -> int:
    """Register what the iPhone shared, then process every new batch and item in the owner's queue order (WO20), one
    at a time and looking again after each: the card the owner needs next is ready first, and an item sent back for
    reprocessing by an answer jumps ahead of the rest. Each is taken once per tick."""
    n = _scan_inbox(s, db)
    done: set[tuple[str, str]] = set()
    imported = 0
    while job := next((j for j in approve.processing_order(db) if j not in done and not waiting_retry(db, j[1])),
                      None):
        done.add(job)
        kind, ref = job
        if kind == approve.NEW_ITEM and (row := db.item(ref)) is not None and row["import_of"]:
            if imported >= IMPORTS_A_TICK:
                break           # WO73: her own listings' items go two a tick — a share of hers is looked for between
            imported += 1
        started = time.monotonic()                       # the Mac's clock that stops while it sleeps
        slept = _sleep_watch()
        if kind == approve.NEW_BATCH:
            _guard(db, ref, lambda: pipeline.process_batch(s, db, ref), lambda: db.set_batch(ref, status="failed"),
                   slept)
        else:
            _guard(db, ref, lambda: pipeline.process_item(s, db, ref), lambda: db.set_item(ref, status="failed"),
                   slept)
        # the daily window's estimate (WO28 §2) is the median of these
        db.log(ref, "worked", {"kind": "batch" if kind == approve.NEW_BATCH else "item",
                               "seconds": round(time.monotonic() - started, 1)})
        alerts.progress(db, f"{'batch' if kind == approve.NEW_BATCH else 'item'} {ref}")      # WO49: the watcher
        n += 1
    return n


def _scan_inbox(s, db) -> int:
    """Register what the iPhone shared. WO49 (live 2026-10-24: one iCloud folder in "Resource deadlock avoided" made
    every look fail for 71 minutes — her other share, whole on the Mac, and a 20-photo upload waited behind it):

    1. the direct uploads first, and never through iCloud: fetched from thrift-api into a LOCAL folder
       (`uploads.intake`, on the Mac's own disk) and taken from there;
    2. then the iCloud inbox, ONE FOLDER AT A TIME: a folder macOS can't read now (busy, dataless, refused) is skipped
       for this look and retried on the next ones, quietly (`alerts.busy` per folder: the ops chat hears once if it
       lasts 10 minutes) — never a reason to drop the other folders.

    A read of the inbox itself that macOS refuses or interrupts (python3.14 still waiting for its iCloud Drive
    permission) is not an error to report each time (WO22): retried quietly on the next tick, one message if it
    lasts (alerts.inbox_trouble); iCloud busy with the whole inbox (EDEADLK, WO29) is quieter still. The start and
    the end of each look are recorded: a finished look is the watcher's progress (WO49). Processing of the items
    already split goes on either way."""
    alerts.scan_started(db)
    n, empty = 0, []
    try:
        if uploads.due(db):                                   # WO45 §2: the shares the iPhone sent straight to the API
            uploads.fetch_new(s, db)                          # (never raises; WO49: into the local intake folder)
        uploads.held_tick(s, db)                              # WO56 §6: uploads that didn't finish (their one line)
    except Exception as e:  # noqa: BLE001 — the uploads never stop the look
        db.log(None, "error", traceback.format_exc())
        print(f"[uploads] {type(e).__name__}: {e}")
    for folder in pipeline.upload_folders(s):                # WO49: on the Mac's own disk — iCloud can't hold them
        n += _take_one(s, db, folder, empty)
    try:
        icloud = pipeline.ready_folders(s, db)                # per folder: one that can't be read is skipped (WO49)
    except OSError as e:                                      # the inbox ITSELF couldn't be listed
        alerts.look_ended(db)                                 # the watcher: the loop is alive, it looks again
        if alerts.icloud_busy(e):
            alerts.busy(db, "the inbox", f"{type(e).__name__}: {e}")
            return n
        if not alerts.inbox_unreadable(e):
            raise
        alerts.inbox_trouble(db, f"{type(e).__name__}: {e}")
        return n
    for folder in icloud:
        n += _take_one(s, db, folder, empty)
    try:
        pipeline.say_waiting(s, db, empty)                    # WO43: "still on the iPhone", once per share
        photomem.say_skipped(db)                              # WO43: the repeat shares skipped in this look, one line
    except OSError as e:
        db.log(None, "share_lines_skipped", f"{type(e).__name__}: {e}")
    alerts.scan_done(db)
    alerts.inbox_ok(db)
    alerts.not_busy(db, "the inbox")
    if time.time() - float(db.kv_get("late_photos_at") or 0) >= 120:     # WO37: photos that came after a share was taken
        db.kv_set("late_photos_at", str(time.time()))
        try:
            pipeline.late_photos(s, db)
        except OSError as e:                              # the archive in iCloud, busy or refused: next time
            db.log(None, "late_photos_skipped", f"{type(e).__name__}: {e}")
    try:
        shares.refresh_open(db)                           # WO51 §6: what each open share waits for (the API's watchdog)
    except Exception as e:  # noqa: BLE001 — never the look's end
        db.log(None, "error", f"shares.refresh_open: {type(e).__name__}: {e}")
    cleanup.tick(s, db)                                   # WO47: the disk watched, the photo policy once a day
    return n


def _take_one(s, db, folder, empty: list) -> int:
    """One share folder taken (WO42/43: ready, partial, empty, stale). WO49: an OSError from THIS folder (iCloud busy
    with it, a dataless file, a folder gone meanwhile) skips it for this look — the others go on; iCloud's busy word
    is quiet (the ops chat hears once after 10 minutes), anything else is logged and tried again next look."""
    what = f"share {folder.name}"
    try:
        taken = pipeline.take_share(s, db, folder)
    except OSError as e:
        if alerts.icloud_busy(e):
            alerts.busy(db, what, f"{type(e).__name__}: {e}")
        else:
            db.log(None, "share_folder_skipped", {"folder": folder.name, "error": f"{type(e).__name__}: {e}"[:300]})
        return 0
    alerts.not_busy(db, what)
    if taken is None:
        return 0
    if taken[0] in ("empty", "stale"):                       # stale: archived; its private line, if never said
        empty.append((folder, taken[1]))
        return 0
    return 1


def _safe_tick(s, db) -> int:
    """One worker iteration that never kills the service: an error is logged, retried on the next tick, and told
    once (then at most once a day while it keeps happening, WO22)."""
    try:
        return _tick(s, db)
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", traceback.format_exc())
        alerts.once(db, f"❌ worker tick: {type(e).__name__}: {e}")
        return 0


def _sleep_watch():
    """A question to ask after a job: did the Mac sleep while it ran (the lid closed mid-item; WO28)?"""
    wall, mono, wake = time.time(), time.monotonic(), power.last_wake()
    return lambda: power.slept_since(wall, wake, mono)


def _guard(db, ref, fn, on_fail, slept=None) -> None:
    """One batch or item: a failure marks it failed and is told once a day per identical error, whichever item it
    hits (ten items failing on one bad API key are one message; thrift status lists them all). A failure while the
    Mac slept (a model call cut off by the lid closing, WO28) is not the item's: it stays as it was and the next tick
    takes it again. Nor is iCloud still downloading the share's photos (EDEADLK, WO29): retried quietly, the ops chat
    hears only if it lasts 10 minutes. Errors go to the ops chat, never the group."""
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        if slept is not None and slept():
            db.log(ref, "interrupted_by_sleep", f"{type(e).__name__}: {e}")
            return
        if alerts.icloud_busy(e):
            alerts.busy(db, ref, f"{type(e).__name__}: {e}")
            return
        if transient(e) and retry_later(db, ref, f"{type(e).__name__}: {e}"):
            return                                       # WO70: the model's API or the network away — tried again later
        on_fail()
        db.log(ref, "error", traceback.format_exc())
        alerts.once(db, f"❌ {ref}: {type(e).__name__}: {e}")
        return
    alerts.not_busy(db, ref)
    retried(db, ref)


RETRY_WAITS = (600, 1800, 3600, 7200)    # WO70: a share / item the model's API couldn't take: tried again these later
RETRY_KEY = "retry:"                     # kv per ref: {"n", "next", "error", "first"}
_TRANSIENT = ("APIConnectionError", "APITimeoutError", "RateLimitError", "InternalServerError", "OverloadedError",
              "ServiceUnavailableError", "ConnectError", "ConnectTimeout", "ReadTimeout", "WriteTimeout", "PoolTimeout",
              "RemoteProtocolError", "ReadError", "TimeoutError")
_TRANSIENT_STATUS = (408, 409, 429, 500, 502, 503, 504, 529)


def transient(e: BaseException) -> bool:
    """An error that passes by itself: the model's API overloaded / rate-limited / down, the network away (WO70: a
    share failed by one of those used to stay failed for good — "failed batches never retry by themselves")."""
    if type(e).__name__ in _TRANSIENT:
        return True
    status = getattr(e, "status_code", None)
    return isinstance(status, int) and status in _TRANSIENT_STATUS


def retry_later(db, ref: str, error: str, now: float | None = None) -> bool:
    """Leave `ref` as it is (still 'new') and take it again RETRY_WAITS later — up to len(RETRY_WAITS) times; False
    when its tries are spent (the caller marks it failed: the one private line). Its wait sorts it behind the other
    shares (`waiting_retry`): it never holds their cards."""
    t = time.time() if now is None else now
    st = loads(db.kv_get(RETRY_KEY + ref)) or {}
    n = int(st.get("n") or 0)
    if n >= len(RETRY_WAITS):
        db.conn.execute("DELETE FROM kv WHERE key=?", (RETRY_KEY + ref,))
        notify.say(f"❌ {ref} couldn't be processed after {n + 1} tries over {sum(RETRY_WAITS) / 3600:.1f} hours — the "
                   f"model's API kept failing ({error[:160]}). It's set aside; `thrift requeue {ref}` takes it again.")
        return False
    db.kv_set(RETRY_KEY + ref, json.dumps({"n": n + 1, "next": t + RETRY_WAITS[n], "error": error[:300],
                                           "first": st.get("first") or t}))
    db.log(ref, "retry_later", {"try": n + 1, "in_s": RETRY_WAITS[n], "error": error[:300]})
    return True


def retried(db, ref: str) -> None:
    """It went through: its retry record (if any) goes."""
    if db.kv_get(RETRY_KEY + ref) is not None:
        db.conn.execute("DELETE FROM kv WHERE key=?", (RETRY_KEY + ref,))
        db.log(ref, "retry_done", None)


def waiting_retry(db, ref: str, now: float | None = None) -> bool:
    st = loads(db.kv_get(RETRY_KEY + ref)) or {}
    return bool(st) and (time.time() if now is None else now) < float(st.get("next") or 0)


def _tick_unless_worker(s, db) -> None:
    """Dev: process the new rows right now. Prod: leave them to the `thrift run` worker — a second process
    ticking the same DB can pick the same 'new' row (double LLM spend, double pings, last writer wins)."""
    if s.is_prod:
        print("queued — the worker will pick it up within 15 s")
    else:
        _tick(s, db)


POLL_LINK = {"fails": 0, "since": None, "kinds": {}, "first": ""}   # the Telegram link's outage now (Alex, 10-27)
POLL_TIMEOUT_MAX = 25        # a long poll stays under 30 s (Alex, 2026-10-27): the settings' value is capped here
QUIET_NAP = 15               # WO54 §3: the Telegram thread's pause between looks at the clock in the quiet hours


def poll_backoff(fails: int) -> float:
    """The pause after the Nth failed poll in a row: 5, 10, 20, 40, then 60 s — never a poll every 5 s all night
    (14 days before this: 4,868 failed polls, most of them in the night's dark wakes)."""
    return float(min(60, 5 * 2 ** max(0, fails - 1)))


def _safe_poll(s, db, bot, timeout: int) -> int:
    """One Telegram long poll that never kills the worker. A link failure (no network, DNS, a reset, a timeout,
    Telegram's own 5xx) is ONE event per outage — `telegram_down` at its first failure, `telegram_up` with how long,
    how many polls and what kinds when a poll works again — and backs off (poll_backoff); held lines go out once it
    is back (notify.flush_held). Anything else is a bug: its traceback is logged as before."""
    from thrift_agent import telegram
    link = POLL_LINK
    try:
        n = approve.poll_once(s, db, bot, min(int(timeout), POLL_TIMEOUT_MAX))
    except Exception as e:  # noqa: BLE001
        if not str(e).startswith("telegram getUpdates"):
            db.log(None, "error", traceback.format_exc())
            print(f"[telegram] poll failed: {type(e).__name__}: {e}")
            time.sleep(5)
            return 0
        link["fails"] += 1
        kind = telegram.failure_kind(e)
        link["kinds"][kind] = link["kinds"].get(kind, 0) + 1
        if link["fails"] == 1:
            link["since"], link["first"] = datetime.now(timezone.utc), f"{type(e).__name__}: {e}"[:300]
            db.log(None, "telegram_down", {"kind": kind, "why": link["first"]})
            print(f"[telegram] link down ({kind}): {e}")
        time.sleep(poll_backoff(link["fails"]))
        return 0
    if link["fails"]:
        down = (datetime.now(timezone.utc) - link["since"]).total_seconds() if link["since"] else 0
        db.log(None, "telegram_up", {"down_s": round(down), "failed_polls": link["fails"], "kinds": link["kinds"],
                                     "first": link["first"]})
        print(f"[telegram] link back after {round(down)} s ({link['fails']} failed polls: {link['kinds']})")
        link.update(fails=0, since=None, kinds={}, first="")
    try:
        notify.flush_held(db)                          # the lines Telegram couldn't be reached for, now it can
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", f"flush_held: {type(e).__name__}: {e}")
    return n


def _safe_pump(s, db) -> None:
    """Send the next question if none is open; an error (Telegram down) is logged and retried on the next turn — and
    past 10 minutes of it, ONE private line says the queue can't send (the owner, 2026-10-20: never a silent queue)."""
    try:
        approve.pump(s, db)
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", traceback.format_exc())
        print(f"[telegram] send failed: {type(e).__name__}: {e}")
        try:
            approve.note_send_failure(db, f"{type(e).__name__}: {e}")
        except Exception:  # noqa: BLE001 — the note never stops the worker
            pass


def _quiet_turn(s, db) -> str | None:
    """WO54 §3, the owner's quiet hours, in the worker: "closing" from 8:20 (nothing new starts — no inbox take, no
    batch or model call, no late photos, no cleanup, no card from this thread, no window catch-up; a model call in hand
    has finished: this runs between jobs) — the changes made so far still go to thrift-api; "quiet" from 8:30 to 2:00
    PM (nothing at all; the worker asks for its own stop when the calendar job didn't come); else None. The Telegram
    thread still applies her answers until 8:30."""
    from thrift_agent import quiet, quietctl
    try:
        if not quiet.closing(None, db):
            return None
        inside = quiet.is_quiet(None, db)
        if inside:
            quietctl.ask_stop(s, db, "worker")
        alerts.progress(db, "quiet hours")               # WO49's watcher: a turn idle on purpose is no stall
        return "quiet" if inside else "closing"
    except Exception as e:  # noqa: BLE001 — the quiet hours never stop the worker
        db.log(None, "error", f"quiet hours: {type(e).__name__}: {e}")
        return None


def _worker_iteration(s, db, interval: int, window: daily.Window | None = None) -> None:
    """One turn of the worker's main thread: notice a wake (the daily window's catch-up and "Back online"), process
    the inbox in the queue's order, send the next question if none is open, bring the window's status message up to
    date, sleep. Telegram's side (replies, buttons, the next question after an answer) runs on its own thread, so the
    owner is answered at once while items are still being processed. WO54 §3: in the owner's quiet hours none of it."""
    if quiet_turn := _quiet_turn(s, db):
        if quiet_turn == "closing":
            _safe_sales(db)                               # what changed before 8:20 still reaches thrift-api
        time.sleep(interval)
        return
    began = None
    if window is not None:
        try:
            began = window.step()
        except Exception as e:  # noqa: BLE001 — the window's side never stops the worker
            db.log(None, "error", traceback.format_exc())
            print(f"[window] {type(e).__name__}: {e}")
    if window is None or not window.lid_closed:          # lid closed: a short maintenance wake, nothing is started
        _safe_tick(s, db)
        _safe_pump(s, db)
        _safe_window(db, window.update if window else None)
        _safe_sales(db, force_beat=bool(began))         # WO33: the changes to thrift-api, the heartbeat on a wake
    else:
        alerts.idle(db)                                  # WO49: the lid closed is no stall (nothing is owed)
    time.sleep(interval)


def _safe_sales(db, force_beat: bool = False) -> None:
    """Sales tracking's turn (WO33): never the reason the worker stops (the API away is a quiet event)."""
    from thrift_agent import sales
    try:
        sales.tick(db, force_beat=force_beat, info=beat_info(db))
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", f"sales tick: {type(e).__name__}: {e}")


def _questions(db) -> dict | None:
    try:
        from thrift_agent import approve
        return approve.questions_today(db)
    except Exception:  # noqa: BLE001 — the heartbeat never fails for one part of it
        return None


def beat_info(db) -> dict:
    """WO49: what the heartbeat to thrift-api carries — the worker's PROGRESS, not only that it is alive (live
    2026-10-24: the heartbeat said "online" for 71 minutes while no share could be taken): the last finished look,
    the last progress, the last upload poll, and the day's cleanup (the 9 PM summary says it, not a line of its own)."""
    def kv(key: str):
        value = db.kv_get(key)
        try:
            return json.loads(value) if value and value[:1] in "{[" else value
        except ValueError:
            return value
    from thrift_agent import alarm, formcheck, health, quiet
    from thrift_agent.ebay import duties as ebay_duties
    try:                                                   # WO57: is eBay on; the month's free listings (the 9 PM line)
        ebay = ebay_duties.beat(settings(), db)
    except Exception as e:  # noqa: BLE001 — the heartbeat never fails for one part of it
        ebay = {"on": False, "error": type(e).__name__}
    from thrift_agent import imports, relistcycle          # WO71: the 9 PM "Today: … · 7 relisted"
    try:                                                   # WO73: "… · 4 imported"
        imported = imports.beat(settings(), db)
    except Exception as e:  # noqa: BLE001 — the heartbeat never fails for a line
        imported = {"error": type(e).__name__}
    return {"relists": relistcycle.beat(settings(), db), "imports": imported,
            "inbox_look": kv(alerts.SCAN_DONE), "progress": kv(alerts.PROGRESS), "uploads_poll": kv(uploads.LAST_POLL),
            "cleanup": kv(cleanup.LAST), "formcheck": formcheck.beat(db),   # WO52 §3: the 9 PM sites line
            "sites": health.beat(db), "alarms": alarm.beat(db),            # WO53 §3: why a site is ✗, the 🚨 said
            "quiet": quiet.beat(db),                       # WO54 §3: thrift-api mirrors the owner's quiet hours
            "ebay": ebay, "questions": _questions(db),     # WO58: the day's questions, for the 9 PM line
            "orders_reads": _orders_reads(db),             # WO72 §2: each site's orders read and its per-sale reads
            **_stall_facts(db)}                            # WO70: what thrift-api's stall nets read


def _orders_reads(db) -> dict | None:
    """WO72 §2: the heartbeat's `orders_reads` (thrift-api's daily watchdog line). Never raises."""
    try:
        from thrift_agent import salestatus
        return salestatus.beat(db)
    except Exception as e:  # noqa: BLE001 — the heartbeat goes without it
        db.log(None, "error", f"orders_reads for the heartbeat: {type(e).__name__}: {e}"[:300])
        return None


def _stall_facts(db) -> dict:
    """WO70: the facts thrift-api's watchdog needs to say why nothing goes up — the services running (the worker sends
    this; the poster's own heartbeat says if it runs), the last deploy's result (deploy/deploy_wrapper.sh writes
    ~/thrift/var/last_deploy.json), the battery, the memory wait, the Thrift Chrome's extension. Never raises."""
    out: dict = {}
    try:
        p = daily.poster_now(db)
        st = json.loads(db.kv_get(daily.POSTER_STATE) or "{}")
        out["services"] = {"worker": True, "poster": {"running": bool(p.running), "beat": st.get("beat")}}
    except Exception as e:  # noqa: BLE001
        out["services"] = {"worker": True, "error": type(e).__name__}
    try:
        f = Path.home() / "thrift" / "var" / "last_deploy.json"
        if settings().is_prod and f.is_file():
            out["deploy"] = json.loads(f.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — unknown: thrift-api says nothing about it
        pass
    try:
        b = power.battery()
        if b is not None:
            out["battery"] = {"percent": b.percent, "ac": b.on_ac}
    except Exception:  # noqa: BLE001
        pass
    try:
        from thrift_agent import memory
        out["memory"] = memory.beat(db)
    except Exception:  # noqa: BLE001
        pass
    try:
        from thrift_agent import crosslist, humansteps
        link = json.loads(db.kv_get(crosslist.EXT_LINK) or "{}")
        out["ext"] = {"link": link.get("link"), "installed": humansteps.extension_installed()}
    except Exception:  # noqa: BLE001
        pass
    return out


def _safe_window(db, fn) -> None:
    """The daily window's side of a turn (WO28): never the reason the worker stops."""
    if fn is None:
        return
    try:
        fn()
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", traceback.format_exc())
        print(f"[window] {type(e).__name__}: {e}")


def _telegram_iteration(s, db, bot, state: dict) -> None:
    """One turn of the Telegram thread: long-poll for the owner's replies and button presses (each answer sends the
    next question), make sure one question is out, and every RESEND_CHECK_SECONDS look after the queue
    (resend_pending: since WO37 nothing is ever sent twice). WO54 §3: inside the owner's quiet hours it reads nothing
    either — her answers wait on Telegram (kept 24 h) and are taken at 2:00 PM, answered then."""
    from thrift_agent import quiet
    if quiet.is_quiet(None, db):
        time.sleep(QUIET_NAP)
        return
    _safe_poll(s, db, bot, int(s.get("telegram.poll_timeout", 25)))
    _safe_pump(s, db)
    try:                                                   # WO69: a "show" the poster never answered: answered here
        from thrift_agent import humansteps
        humansteps.overdue_show(db, s=s)
    except Exception as e:  # noqa: BLE001
        db.log(None, "error", f"overdue show: {type(e).__name__}: {e}")
    if started := alerts.scan_stuck(db):                   # the main thread waits on macOS's permission prompt
        alerts.inbox_trouble(db, f"inbox scan stuck since {started}", since=started)
    if (why := alerts.watcher_stalled(db)) and power.lid_closed() is not True:   # WO42: the watcher's heartbeat
        alerts.restart_watcher(db, why)                    # one private line, then launchd starts the worker again
    if time.monotonic() - state.get("last_resend", 0) >= RESEND_CHECK_SECONDS:
        state["last_resend"] = time.monotonic()
        try:
            approve.resend_pending(s, db)
        except Exception as e:  # noqa: BLE001
            db.log(None, "error", traceback.format_exc())
            print(f"[telegram] resend failed: {type(e).__name__}: {e}")


def _telegram_loop(s, bot) -> None:
    """The Telegram thread, on its own DB connection (a sqlite3 connection belongs to one thread; WAL lets both
    write)."""
    db = _db()
    state = {"last_resend": time.monotonic()}
    while True:
        _telegram_iteration(s, db, bot, state)


@app.command()
def run(interval: int = 15) -> None:
    """Watch the inbox, process batches/items and talk to the owner on Telegram, forever (the worker service)."""
    s = settings()
    try:
        lock = runlock.hold(s.path("db").parent / WORKER_LOCK)   # one worker: two would split the Telegram updates
    except runlock.AlreadyRunning as e:
        print(f"[red]not started[/]: {escape(str(e))}")
        raise typer.Exit(1) from None
    db = _db()
    s.ensure_dirs()
    if s.is_prod:
        notify.check(s)                                   # a silent Telegram is not an option on the Mac
    try:
        if changed := pipeline.apply_brand_rule(s, db):        # once: the 2026-10-27 brand rule for items waiting
            print(f"brand rule applied: {', '.join(changed)}")
    except Exception as e:  # noqa: BLE001 — never the reason the worker doesn't start
        db.log(None, "error", f"brand rule: {type(e).__name__}: {e}")
    try:
        from thrift_agent import imports
        if fixed := imports.repair(db):                     # WO73: her NWT imports made with Poshmark's code
            print(f"imports repaired: {', '.join(fixed)}")
    except Exception as e:  # noqa: BLE001 — never the reason the worker doesn't start
        db.log(None, "error", f"imports repair: {type(e).__name__}: {e}")
    bot = approve.bot_for(s)
    print(f"worker watching {s.path('inbox')}" + (" — Telegram on" if bot else " — Telegram off (dev: messages print)"))
    # The daily window (WO28): its first step() is the start's catch-up — the inbox, "Back online" when there is work,
    # the open question re-sent only if it is old (never at each deploy) — and so is every wake with the lid open.
    # WO29: the window's status message and "Back online" go to the ops chat; the group hears neither.
    window = daily.Window(s, db, approve.ops_bot_for(s), scan=lambda: _scan_inbox(s, db))
    telegram = None
    if bot:
        telegram = threading.Thread(target=_telegram_loop, args=(s, bot), name="telegram", daemon=True)
        telegram.start()
    try:
        while lock:                                       # the lock is held for as long as this loop runs
            if telegram is not None and not telegram.is_alive():
                raise SystemExit("the Telegram thread stopped — exiting so launchd restarts the worker")
            _worker_iteration(s, db, interval, window)
    finally:
        window.awake.hold(False)


@app.command()
def process(folder: Path) -> None:
    """One-off: treat FOLDER as a shared batch (dev: point it at any folder of photos)."""
    s, db = settings(), _db()
    s.ensure_dirs()
    bid = pipeline.register(s, db, folder.resolve())
    if bid is None:                                   # already registered — or nothing to register
        row = db.conn.execute("SELECT id FROM batches WHERE src_dir=?", (str(folder.resolve()),)).fetchone()
        if row is None:
            raise typer.BadParameter(f"no photos found in {folder}")
        bid = row[0]
    pipeline.process_batch(s, db, bid)
    b = db.batch(bid)
    print(f"batch {bid}: {b['status']}  sheet: {s.path('work') / bid / 'contact_sheet.png'}")
    if b["status"] == "split":
        _tick_unless_worker(s, db)


@app.command()
def confirm(batch_id: str, cmd: str = typer.Argument("ok")) -> None:
    """Accept or correct a batch split: ok | 12>2 | split 7 | merge 2 3 | drop 7"""
    s, db = settings(), _db()
    pipeline.confirm(s, db, batch_id, cmd)
    print(f"[green]split[/] {batch_id}")
    for kind in ("batch", "regroup"):                             # the Telegram copy of this question is answered
        db.outbox_resolve(kind, batch_id)
    approve.announce(s, f"batch {batch_id}: confirmed from the CLI ({cmd})")
    _tick_unless_worker(s, db)
    approve.pump(s, db)                                           # the next question, if one is ready


@app.command()
def answer(item_id: str, note: str) -> None:
    """Answer a needs-info / needs-owner item, e.g.  thrift answer i_... "size 8, brand Vince" """
    s, db = settings(), _db()
    outcome = pipeline.answer(s, db, item_id, note)
    for kind in ("item", "owner_q"):
        db.outbox_resolve(kind, item_id)
    approve.announce(s, f"{item_id}: answered from the CLI: {note!r} -> {outcome}")
    _tick_unless_worker(s, db)
    approve.pump(s, db)


@app.command()
def price(item_id: str, amount: int) -> None:
    """Approve or set the owner's price for an item (the CLI twin of the Telegram Approve/Change buttons)."""
    s, db = settings(), _db()
    status = pipeline.set_price(s, db, item_id, amount)
    print(f"[green]${amount}[/] set for {item_id} — status {status}")
    if status != "awaiting_price":                                 # a held re-share keeps its message pending
        db.outbox_resolve("item", item_id)
    approve.announce(s, f"{item_id}: price ${amount} set from the CLI -> {status}")
    approve.pump(s, db)                                            # the next card (one at a time)


@app.command()
def condition(item_id: str, choice: str = typer.Argument(..., metavar="nwt|like_new|good")) -> None:
    """Answer "Brand new or worn?" for a pair of shoes (the CLI twin of the [NWT] [Like New] [Good] buttons): nwt =
    new with tags, like_new = brand new without tags, good = worn. The item is reprocessed with that condition and
    the price card follows."""
    s, db = settings(), _db()
    try:
        pipeline.set_condition(s, db, item_id, choice)
    except ValueError as e:
        print(f"[red]not set[/] {item_id}: {e}")
        raise typer.Exit(1) from None
    db.outbox_resolve("condition", item_id)                          # the pending question is settled
    label = approve.CONDITION_TAPPED[pipeline.owner_choice(choice)]
    print(f"[green]{label}[/] set for {item_id} — reprocessing, the price card follows")
    approve.announce(s, f"{item_id}: condition {label} set from the CLI - repricing")
    _tick_unless_worker(s, db)
    approve.pump(s, db)


@app.command()
def kids(item_id: str, choice: str = typer.Argument(..., metavar="girls|boys")) -> None:
    """Answer "Girls or Boys?" for a kids item (the CLI twin of the [Girls] [Boys] buttons): which of Poshmark's
    size lists its size is picked from. No reprocessing; the price card follows if it hasn't been priced yet."""
    s, db = settings(), _db()
    try:
        status = pipeline.set_kids_gender(s, db, item_id, choice)
    except ValueError as e:
        print(f"[red]not set[/] {item_id}: {escape(str(e))}")
        raise typer.Exit(1) from None
    db.outbox_resolve("kids", item_id)
    print(f"[green]{choice.strip().lower()}[/] set for {item_id} — status {status}")
    approve.announce(s, f"{item_id}: {choice.strip().lower()} set from the CLI")
    approve.pump(s, db)


@app.command()
def recover(ref: str, recheck: bool = typer.Option(
        False, "--recheck", help="ask the front check and the upright check again (model calls) instead of keeping "
                                 "the item's stored ones"),
            relabel: bool = typer.Option(False, "--relabel", help="read the labels again (one model call; WO27)")) -> None:
    """Recompute ONLY the cover (which photo shows the front, turned upright), the photo order, the category and the
    size of an item — or of every item of a batch (b_...) — that is not on the marketplace. Price, approved price,
    condition and Girls/Boys answers and the listing text stay; nothing settled is asked again (WO23). The item's
    stored front check is kept (run twice, nothing changes; --recheck asks it again), and a waiting card is sent
    again only when what it shows changed (WO24).  e.g.  thrift recover b_...  |  thrift recover i_..."""
    s, db = settings(), _db()
    if ref.startswith("b_"):
        if db.batch(ref) is None:
            print(f"[red]unknown batch[/] {ref}")
            raise typer.Exit(1)
        ids = [r[0] for r in db.conn.execute("SELECT id FROM items WHERE batch_id=? ORDER BY seq", (ref,))]
    else:
        ids = [ref]
    done = 0
    for iid in ids:
        try:
            out = pipeline.recover_item(s, db, iid, recheck=recheck, relabel=relabel)
        except ValueError as e:
            print(f"[yellow]left as it is[/] {iid}: {escape(str(e))}")
            continue
        done += 1
        b = out["before"]
        card = {"sent again": "card sent again", "changed": "card changed (goes out when its turn comes)",
                "unchanged": "card unchanged (not sent again)"}.get(out.get("card"), "no card")
        print(f"[green]recovered[/] {iid}: cover #{out['cover']} ({out['role']}, front check: {out['view']}, turned "
              f"{out['upright']}°) was #{b['cover']}; category {escape(out['category'])} › "
              f"{escape(str(out.get('subcategory') or '-'))} was {escape(str(b['category']))} › "
              f"{escape(str(b.get('subcategory') or '-'))}; size {out['size']} was {b['size']}; questions: "
              f"{escape('; '.join(out['questions'])) or 'none'}; {out['status']}; {card}")
        if out.get("features") is not None:                      # WO26: what the labels gave, and the title now
            print(f"    title: {escape(str(out.get('title')))} | {escape(out['features'])}")
    if not done and len(ids) == 1:
        raise typer.Exit(1)
    approve.pump(s, db)                                           # a card that changed comes again, one at a time


@app.command()
def reprocess(item_id: str) -> None:
    """Send an item that waits for the owner (or is ready) through the pipeline again, in place — today's prompts and
    copy rules (a set's "2-Piece Set"), the owner's answers kept (price, condition, Girls/Boys, cover, category, no
    brand). Its card stays open meanwhile and is sent again only when what it shows changed (WO25). Model calls.
    e.g.  thrift reprocess i_..."""
    s, db = settings(), _db()
    try:
        out = pipeline.reprocess(s, db, item_id)
    except ValueError as e:
        print(f"[red]not reprocessed[/] {item_id}: {escape(str(e))}")
        raise typer.Exit(1) from None
    card = {"sent again": "card sent again", "changed": "card changed (goes out when its turn comes)",
            "unchanged": "card unchanged (not sent again)"}.get(out.get("card"), "no card")
    print(f"[green]reprocessed[/] {item_id}: {escape(str(out.get('title')))}; {escape(str(out.get('category')))}; "
          f"{out['status']}; {card}")
    if out.get("features") is not None:
        print(f"    {escape(out['features'])}")
    approve.pump(s, db)


@app.command()
def edit(item_id: str,
         title: str = typer.Option(None, "--title", help="the listing's title, exactly (at most 80 characters)"),
         brand: str = typer.Option(None, "--brand", help="the brand, spelled as Poshmark lists it ('no brand' for none)"),
         sizes: str = typer.Option(None, "--sizes", help="a set's pieces and their sizes: 'Cardigan=S,Pants=XS'")
         ) -> None:
    """Set an item's title and/or brand exactly as given (WO27): the owner's words, kept through any reprocessing; no
    model call, the price kept. Not for an item already on the marketplace. `--sizes` (WO33): a set's pieces with
    their own sizes — listed under the bigger one, the description says which piece is which.
    e.g.  thrift edit i_... --brand 'J. Crew' --title 'J. Crew 100% Merino Wide Leg Sweater Pants Blue size M'
          thrift edit i_... --sizes 'Cardigan=S,Pants=XS'"""
    if title is None and brand is None and sizes is None:
        print("[red]nothing to set[/]: give --title, --brand and/or --sizes")
        raise typer.Exit(1)
    s, db = settings(), _db()
    try:
        status = db.item(item_id)["status"] if db.item(item_id) else None
        if sizes is not None:
            pairs = [tuple(part.replace(":", "=").split("=", 1)) for part in sizes.split(",") if part.strip()]
            if any(len(pair) != 2 for pair in pairs):
                raise ValueError("--sizes takes piece=size pairs: 'Cardigan=S,Pants=XS'")
            status = pipeline.set_piece_sizes(s, db, item_id, pairs)
        if title is not None or brand is not None:
            status = pipeline.edit_listing(s, db, item_id, title=title, brand=brand)
    except ValueError as e:
        print(f"[red]not set[/] {item_id}: {escape(str(e))}")
        raise typer.Exit(1) from None
    posh = (loads(db.item(item_id)["renders"]) or {}).get("poshmark") or {}
    print(f"[green]set[/] {item_id}: {escape(str(posh.get('title')))} · brand {escape(str(posh.get('brand')))} · "
          f"${posh.get('price')} · {status}")
    approve.announce(s, f"{item_id}: " + ", ".join(f"{k} '{v}'" for k, v in (("title", title), ("brand", brand),
                                                                            ("sizes", sizes)) if v)
                     + " set from the CLI")
    approve.pump(s, db)


@app.command()
def category(item_id: str, path: str = typer.Argument(..., metavar='"<category › subcategory>"')) -> None:
    """Answer "Which category?" (the CLI twin of its buttons): a real Poshmark path, e.g. "Skirts › Skirt Sets" or
    "Shorts" ("Kids > Matching Sets" for another department). The model's own pick is settled at once; another path
    reprocesses the item with it."""
    s, db = settings(), _db()
    it = db.item(item_id)
    facts = pipeline.Facts.model_validate(loads(it["facts"])) if it is not None and it["facts"] else None
    placed = pipeline.taxonomy.parse_path(path, facts) if facts else None
    try:
        if placed is None:
            raise ValueError(f"no such Poshmark category: {path!r}" if facts else f"item {item_id} has no listing yet")
        status = pipeline.set_category(s, db, item_id, placed)
    except ValueError as e:
        print(f"[red]not set[/] {item_id}: {escape(str(e))}")
        raise typer.Exit(1) from None
    db.outbox_resolve("category", item_id)
    label = pipeline.taxonomy.path_label(placed)
    print(f"[green]{escape(label)}[/] set for {item_id} — status {status}")
    approve.announce(s, f"{item_id}: category {label} set from the CLI")
    _tick_unless_worker(s, db)
    approve.pump(s, db)


@app.command()
def redo(batch_id: str) -> None:
    """Rebuild a batch's items from the grouping already confirmed (no new contact sheet): every item that never
    reached the site goes through the pipeline again — new cover, new price, a new card in the queue — and its
    Telegram messages are closed. An item that is posting, posted, drafted or an unconfirmed publish is left as it
    is, and so is one the owner dropped as a re-share. The owner's condition and Girls/Boys answers are kept; the
    price is asked again.  e.g.  thrift redo b_..."""
    s, db = settings(), _db()
    try:
        rebuilt, kept = pipeline.redo_batch(s, db, batch_id)
    except ValueError as e:
        print(f"[red]not rebuilt[/] {batch_id}: {escape(str(e))}")
        raise typer.Exit(1) from None
    n = len(rebuilt)
    print(f"[green]rebuilding[/] {n} item{'s' if n != 1 else ''} of {batch_id}: " + ", ".join(rebuilt))
    for line in kept:
        print(f"[yellow]left as it is[/] {escape(line)}")
    approve.announce(s, f"batch {batch_id}: {n} item{'s' if n != 1 else ''} rebuilt from the CLI — new cards follow, "
                        "one at a time")
    _tick_unless_worker(s, db)
    approve.pump(s, db)


@telegram_app.command("setup")
def telegram_setup() -> None:
    """Print the chat ids and user ids seen in recent updates, to fill TELEGRAM_CHAT_ID and
    TELEGRAM_ALLOWED_USER_IDS in .env. Send the bot a message (or /start in the group) first."""
    from thrift_agent.telegram import Bot
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise typer.BadParameter(f"TELEGRAM_BOT_TOKEN is not set (read {config.ENV_FILE}"
                                 f"{'' if config.ENV_FILE.exists() else ', which does not exist'}); "
                                 "create the bot with @BotFather and put the token there")
    updates = Bot(token, os.getenv("TELEGRAM_CHAT_ID", ""), set()).get_updates(offset=None, timeout=0)
    chats, users = {}, {}
    for u in updates:
        msg = u.get("message") or (u.get("callback_query") or {}).get("message") or {}
        sender = (u.get("message") or {}).get("from") or (u.get("callback_query") or {}).get("from") or {}
        chat = msg.get("chat") or {}
        if chat.get("id") is not None:
            chats[chat["id"]] = chat.get("title") or chat.get("username") or chat.get("first_name") or chat.get("type", "")
        if sender.get("id") is not None:
            users[sender["id"]] = sender.get("username") or sender.get("first_name") or ""
    if not updates:
        print("no updates seen — send the bot a message (in a group: reply to it or /start), then run this again")
    for cid, name in chats.items():
        print(f"chat  {cid}  {name}   → TELEGRAM_CHAT_ID={cid}")
    for uid, name in users.items():
        print(f"user  {uid}  {name}   → add to TELEGRAM_ALLOWED_USER_IDS")


@telegram_app.command("test")
def telegram_test(text: str = typer.Option("thrift-agent: test message — the bot can reach this chat.", "--text",
                                           help="What to send, e.g. --text 'worker started over SSH'"),
                  ops: bool = typer.Option(False, "--ops", help="to the ops chat instead of the group")) -> None:
    """Send a test message to TELEGRAM_CHAT_ID (the group) with the configured bot — or, with --ops, to the ops chat
    (TELEGRAM_OPS_CHAT_ID, the owner's private chat: it works once he has sent the bot /start)."""
    s = settings()
    bot = approve.ops_bot_for(s) if ops else approve.bot_for(s)
    if bot is None:
        raise typer.BadParameter("Telegram is not configured: telegram.enabled plus TELEGRAM_BOT_TOKEN, "
                                 f"TELEGRAM_CHAT_ID and TELEGRAM_ALLOWED_USER_IDS in {config.ENV_FILE}"
                                 + (" — and an ops chat: TELEGRAM_OPS_CHAT_ID or telegram.ops_chat_id" if ops else ""))
    mid = bot.send_message(text)
    print(f"[green]sent[/] message {mid} to {'the ops chat' if ops else 'the group'} ({bot.chat_id})")


MARKETPLACE = typer.Option(None, "--marketplace", metavar="poshmark|depop|vinted", help="Which marketplace (WO30)")


@app.command()
def requeue(item_id: str, marketplace: str = typer.Argument(None), mp: str = MARKETPLACE) -> None:
    """Queue a failed, skipped or dry-run listing again, or an item the poster parked with a question, as it is (only
    rows with NO listing URL: anything that reached the site is reconciled by hand, never re-posted). A failed batch
    (b_...) goes back to the worker, which splits it again on its next tick.
    e.g.  thrift requeue i_...  |  thrift requeue i_... --marketplace depop  |  thrift requeue b_..."""
    s, db = settings(), _db()
    marketplace = mp or marketplace
    if item_id.startswith("b_"):
        try:
            pipeline.requeue_batch(s, db, item_id)
        except ValueError as e:
            print(f"[red]not queued[/] {item_id}: {e}")
            raise typer.Exit(1) from None
        print(f"[green]queued[/] batch {item_id} — the worker (thrift run) splits it again within ~15 s")
        return
    done = pipeline.requeue(s, db, item_id, marketplace)
    print(f"[green]queued[/] {item_id}: {', '.join(done)}")


@app.command("mark-posted")
def mark_posted(item_id: str, first: str = typer.Argument(..., metavar="[MARKETPLACE] URL"),
                second: str = typer.Argument(None, hidden=True), mp: str = MARKETPLACE) -> None:
    """Record a listing that went live while the poster couldn't find its address (a listing in "unconfirmed
    publish"): checks that the page shows the item's title and price, then marks it posted with that address. Mac
    only. e.g.  thrift mark-posted i_... poshmark https://poshmark.com/listing/...-<id>
          thrift mark-posted i_... https://www.depop.com/products/.../ --marketplace depop"""
    from thrift_agent.post.base import PosterError
    from thrift_agent.post.runner import mark_posted as run_mark_posted
    s, db = settings(), _db()
    marketplace, url = (first, second) if second is not None else ((mp or "poshmark"), first)
    marketplace = mp or marketplace
    if s.is_prod:
        notify.check(s)
    if daily.poster_now(db).running:                     # the poster service has Chrome: it checks the page (WO28)
        try:
            address = pipeline.request_posted(s, db, item_id, url, marketplace)
        except ValueError as e:
            print(f"[red]not marked[/] {item_id}: {escape(str(e))}")
            raise typer.Exit(1) from None
        print(f"[green]queued[/] {item_id}: the running poster opens {address} between listings and records it "
              "(✅ confirmed live in Telegram)")
        return
    try:
        address = asyncio.run(run_mark_posted(s, db, item_id, marketplace, url))
    except (ValueError, RuntimeError, PosterError) as e:
        print(f"[red]not marked[/] {item_id}: {e}")
        raise typer.Exit(1) from None
    print(f"[green]posted[/] {item_id} on {marketplace}: {address}")


@app.command()
def retry(item_id: str, marketplace: str = typer.Argument("poshmark"), mp: str = MARKETPLACE) -> None:
    """A listing that may be live ("unconfirmed publish": the Mac slept while publishing, or its address wasn't found)
    that you checked on the marketplace and is NOT there: it goes back in line and is listed again. The twin of the
    reply 'retry' (WO28). If it IS there: thrift mark-posted <item> <marketplace> <url>."""
    s, db = settings(), _db()
    marketplace = mp or marketplace
    try:
        pipeline.retry_unconfirmed(s, db, item_id, marketplace)
    except ValueError as e:
        print(f"[red]not retried[/] {item_id}: {escape(str(e))}")
        raise typer.Exit(1) from None
    print(f"[green]back in line[/] {item_id} on {marketplace}: the poster lists it again")
    approve.announce(s, f"{item_id}: retry from the CLI — it goes back in line")


@app.command()
def poster(once: bool = False, dry_run: bool = False,
           allow_dev_browser: bool = typer.Option(False, "--allow-dev-browser",
                                                  help="Open Chrome against the live site on a dev machine "
                                                       "(still a dry-run). The dev machine never touches the shop "
                                                       "otherwise."),
           stage: str = typer.Option(None, "--stage",
                                     help="Dry-run stage for this run: 'form' (fill, read back, Discard) or 'review' "
                                          "(also press Next and record the page after it). Default: "
                                          "poster.dry_run_stage. Never publishes."),
           publish_first: str = typer.Option(None, "--publish-first", metavar="ITEM",
                                             help="Publish this one item, supervised: on the Mac, at the owner-"
                                                  "approved price, after you type LIST (Poshmark) or POST (Depop, "
                                                  "Vinted) in this terminal. Ignores poster.dry_run for this call; "
                                                  "stop the poster service first."),
           mp: str = MARKETPLACE) -> None:
    """Run the Chrome poster (the poster service on the Mac)."""
    from thrift_agent.post.runner import dry_run_stage, publish_first as run_publish_first, run as run_poster
    s = settings()
    if publish_first:
        from thrift_agent.post.base import PosterError
        if s.is_prod:
            notify.check(s)
        try:
            out = asyncio.run(run_publish_first(s, _db(), publish_first, mp=mp or "poshmark"))
        except (ValueError, RuntimeError, PosterError) as e:
            print(f"[red]not published[/] {publish_first}: {e}")
            raise typer.Exit(1) from None
        print(f"{out.status}: {out.url or out.error or out.note or ''}")
        if out.status == "failed":
            raise typer.Exit(1)
        return
    try:
        stage = dry_run_stage(s, stage)
    except ValueError as e:
        raise typer.BadParameter(str(e)) from None
    if s.is_prod:
        notify.check(s)
    asyncio.run(run_poster(s, _db(), once=once, force_dry=dry_run, allow_dev_browser=allow_dev_browser, stage=stage))


@app.command()
def login(site: str = "poshmark") -> None:
    """Open the poster Chrome profile to log in by hand (once per site). Stop the poster service first."""
    from thrift_agent import crosslist as cl
    from thrift_agent.post.base import open_browser
    urls = {"poshmark": "https://poshmark.com/login", "depop": "https://www.depop.com/login/",
            "vinted": "https://www.vinted.com/"}
    if site in cl.CROSS and cl.driver(settings(), site) == "extension":
        print(f"{site} is logged in by hand in the Thrift Chrome window (WO32: its own Dock icon, the second Chrome), "
              f"not in the poster profile. Open {urls[site]} there and log in the normal way.")
        return

    async def go():
        s = settings()
        pw, ctx = await open_browser(s.path("chrome_profile"), s["schedule"]["timezone"])
        page = await ctx.new_page()
        await page.goto(urls[site])
        await asyncio.to_thread(input, f"Log in to {site} in the Chrome window, then press Enter here… ")
        await ctx.close()
        await pw.stop()

    asyncio.run(go())


@app.command()
def titles(review: bool = typer.Option(False, "--review", help="every live title checked against the shop-window rules"),
           send: bool = typer.Option(False, "--send", help="with --review: the one private message (old → new)"),
           apply: bool = typer.Option(False, "--apply", help="the reviewed new titles queued on the sites ('go titles')"),
           check: str = typer.Option(None, "--check", help="one title checked and fixed (nothing changed)")) -> None:
    """WO50: shop-window titles. --check "<title>": what breaks the rules and the fixed title. --review [--send]: every
    live title checked; the ones that break a rule, old → new (with --send: ONE private message; the owner's reply
    'go titles' applies them). --apply: the reviewed titles queued as edits (the twin of 'go titles')."""
    from thrift_agent import titles as titles_mod
    s, db = settings(), _db()
    if check:
        print(f"problems: {escape('; '.join(titles_mod.check(check)) or 'none')}")
        print(f"fixed:    {escape(titles_mod.fix(check))}")
        return
    if review:
        rows = titles_mod.review(db)
        text = titles_mod.review_message(rows)
        print(escape(text))
        if send:
            if notify.ops(text, once=False):              # said only when it really went (the private chat may be down)
                db.log(None, "titles_reviewed", {"items": len(rows)})
                print("sent to the private chat")
            else:
                print("NOT sent: the private chat didn't take it — run it again")
                raise typer.Exit(code=1)
        return
    if apply:
        made = titles_mod.apply_review(s, db)
        print(f"{len(made)} title edit(s) queued — the running poster makes them")
        return
    raise typer.BadParameter("--check, --review or --apply")


SITES = ("poshmark", "depop", "vinted")


@app.command("text")
def text_cmd(item_id: str,
             add_line: str = typer.Option(None, "--add-line", help="a line added to the description, e.g. 'Label size 9.'"),
             title: str = typer.Option(None, "--title", help="the title, exactly (only the sites showing another one)"),
             dry_run: bool = typer.Option(False, "--dry-run", help="each site's edit page filled, never saved")) -> None:
    """WO53 §0.6: a live item's title set, and/or one line added to its description, on every site it is live on —
    the edit page, read back, saved once (the running poster); a site already showing it is left out, and a site whose
    text she changed by hand is left as it is; the record follows. Depop: its title is its description's first line,
    an added line goes before its hashtags."""
    from thrift_agent import edits
    if not add_line and not title:
        print("[red]nothing to set[/]: give --title and/or --add-line")
        raise typer.Exit(1)
    db = _db()
    it = db.item(item_id)
    if it is None:
        print(f"[red]unknown item[/] {item_id}")
        raise typer.Exit(1)
    line, title = (add_line or "").strip(), (title or "").strip()
    posh = (loads(it["renders"]) or {}).get("poshmark") or {}
    descriptions, titled = {}, []
    for row in db.listings_for(item_id):
        site = row["marketplace"]
        if row["status"] != "posted" or not row["url"]:
            continue
        fields = loads(row["fields_json"]) or {}
        current = str(posh.get("description") or "") if site == "poshmark" else str(fields.get("description") or "")
        shown_title = posh.get("title") if site == "poshmark" else fields.get("title") if site == "vinted" else \
            current.split("\n", 1)[0]
        if title and (shown_title or "").strip() != title:
            titled.append(site)
        if line and current and line.lower() not in current.lower():
            descriptions[site] = edits.add_line(current, line)
    made = []
    if titled:                                       # one text edit per site: the title, and its line when it needs one
        made += edits.queue_text(db, item_id, title=title, sites=titled,
                                 descriptions={k: v for k, v in descriptions.items() if k in titled} or None,
                                 dry=dry_run)
    if rest := {k: v for k, v in descriptions.items() if k not in titled}:
        made += edits.queue_text(db, item_id, descriptions=rest, sites=list(rest), dry=dry_run)
    if title and not dry_run:
        from thrift_agent import handedits
        if handedits.retitle(db, item_id, title):        # her title corrected: the item's own, every relist keeps it
            print(escape(f"her title on {item_id} corrected — the item's own now: {title}"))
    if not made:
        print(f"nothing to change: {item_id} shows that on every site it is live on")
        return
    print(f"[green]queued[/] {len(made)} text edit(s) for {item_id}"
          + (" — dry runs: filled, never saved" if dry_run else " — the running poster saves each once"))


@app.command("marks")
def marks_cmd(scan: bool = typer.Option(False, "--scan", help="every live listing whose title / description the "
                                        "trademark guard changes now (nothing changed)"),
              apply: bool = typer.Option(False, "--apply", help="ONE text edit queued per such site (the running "
                                         "poster makes it)"),
              item: str = typer.Option(None, "--item", help="only this item"),
              dry_run: bool = typer.Option(False, "--dry-run", help="with --apply: each edit page filled, never saved")
              ) -> None:
    """WO74 7c: the trademark guard's newer names (the Disney princesses: "Belle" on an unlicensed costume, a
    "Belle-inspired" description) taken off listings that went up before them — one text edit per live site where the
    guard changes its text, never her own title or description, a listing she changed by hand left as it is. New
    listings and relists pass the guard by themselves. Run --apply again after `thrift posh-restore --apply` (Poshmark's
    rows are 'delisted' while the restriction lasts)."""
    from thrift_agent import markfix
    if scan == apply:
        raise typer.BadParameter("one of --scan, --apply")
    s, db = settings(), _db()
    found = markfix.apply(s, db, item, dry=dry_run) if apply else markfix.plan(s, db, item)
    for entry in found:
        print(escape(markfix.line(entry)))
        if apply:
            print(f"  → {'queued' if entry['rows'] else 'not queued (a text edit is in flight there)'}")
    made = sum(len(e.get("rows") or []) for e in found)
    print(f"{len(found)} listing{'s' if len(found) != 1 else ''} to put right"
          + (f" — {made} edit(s) queued{' (dry runs)' if dry_run else ''}" if apply else " (nothing changed)"))


@app.command("vinted-repost")
def vinted_repost_cmd(item_id: str,
                      check: bool = typer.Option(False, "--check", help="likes, views, conversations — read only"),
                      practice: bool = typer.Option(False, "--practice", help="the delete dialog opened and Cancelled"),
                      go: bool = typer.Option(False, "--go", help="checked again, deleted, posted again with its brand"),
                      probe: bool = typer.Option(False, "--probe-delete", help="the delete job, pressing nothing")) -> None:
    """WO52 follow-up: a Vinted listing with no brand deleted and posted again with it — only with no likes, offers or
    conversations; the running poster does it (its listing keeps its price-drop clock; the ✅ card follows)."""
    from thrift_agent import vinted_repost
    steps = [n for n, on in (("check", check), ("practice", practice), ("go", go), ("probe", probe)) if on]
    if len(steps) != 1:
        raise typer.BadParameter("one of --check, --practice, --probe-delete, --go")
    vinted_repost.ask(_db(), item_id, steps[0])
    print(f"asked the running poster: {steps[0]} for {item_id} on Vinted (its lines go to the private chat)")


@app.command("photocheck")
def photocheck_cmd(recheck_not_in_bulk: bool = typer.Option(
                       False, "--recheck-not-in-bulk",
                       help="read every listing flagged 'not in bulk' again, by its own page / data"),
                   since: str = typer.Option("2026-11-01", "--since", help="flags since this day (YYYY-MM-DD)"),
                   dry_run: bool = typer.Option(False, "--dry-run", help="read and report only; nothing recorded"),
                   read_shop: str = typer.Option(None, "--read-shop",
                                                 help="depop | vinted: that shop read in bulk at the running poster's "
                                                      "next photo check (once; read only)")) -> None:
    """WO56 §0.3: the photo check's one-time re-check — each Depop / Vinted listing the old bulk read flagged "not in
    bulk" since --since (and still posted here) read by its OWN data (Depop its listing page, Vinted its item JSON):
    live → the flag cleared; sold → the sale net; 404 → recorded gone from that site once a second read 10 minutes
    later agrees (nothing else taken down, never relisted). The running poster reads them (the extension is its) and
    sends ONE private line with what it found. WO56b: `--read-shop depop|vinted` — that shop read in bulk at the
    running poster's next photo check whatever its 6-hour clock says (one read, read only; the `photocheck_bulk`
    event says how far it went)."""
    from thrift_agent import photocheck
    if read_shop is not None:
        if recheck_not_in_bulk:
            raise typer.BadParameter("one of --recheck-not-in-bulk, --read-shop")
        site = read_shop.strip().lower()
        if site not in ("depop", "vinted"):
            raise typer.BadParameter("--read-shop depop | vinted")
        photocheck.ask_bulk(_db(), site)
        print(f"asked the running poster to read the {site.title()} shop in bulk at its next photo check (within 5 "
              "minutes; read only) — its photocheck_bulk event says how far it went")
        return
    if not recheck_not_in_bulk:
        raise typer.BadParameter("--recheck-not-in-bulk or --read-shop depop|vinted")
    try:
        datetime.fromisoformat(since)
    except ValueError:
        raise typer.BadParameter("--since is a day: YYYY-MM-DD") from None
    by_site = photocheck.ask_recheck(_db(), since, dry=dry_run)
    n = sum(by_site.values())
    if not n:
        print(f"nothing to re-check: no listing still posted was flagged 'not in bulk' since {since}")
        return
    print(f"asked the running poster to read {n} listing(s) by their own data "
          f"({', '.join(f'{k} {v}' for k, v in sorted(by_site.items()))}){' — a dry run' if dry_run else ''}; "
          "the result comes to the private chat at its next photo check (within 5 minutes)")


@app.command("brand-fix")
def brand_fix(item_id: str,
              marketplace: str = typer.Option(None, "--marketplace", help="poshmark | depop | vinted (default: all live)"),
              brand: str = typer.Option(None, "--brand", help="the brand to set (default: the item's own)"),
              dry_run: bool = typer.Option(False, "--dry-run", help="fill the edit page, never save")) -> None:
    """WO52 §0: a live listing's brand set on its edit page (our names, then a sub-line's parent — "Zara TRF
    Collection" → Zara), nothing else changed; made by the running poster, read back."""
    from thrift_agent import edits
    made = edits.queue_brand(settings(), _db(), item_id, [marketplace] if marketplace else None, brand, dry=dry_run)
    print(f"{len(made)} brand edit(s) queued{' (dry runs)' if dry_run else ''} — the running poster makes them")


@app.command()
def pause(site: str) -> None:
    """WO51: the owner's pause of one site (poshmark | depop | vinted) — no new listing there until `thrift resume`;
    the worker and the other sites go on (the global PAUSE file stops everything)."""
    from thrift_agent import health
    if site not in SITES:
        raise typer.BadParameter("poshmark | depop | vinted")
    health.owner_pause(_db(), site, "paused by the owner")
    print(f"{site} paused — `thrift resume {site}` takes it back (after one test run)")


@app.command()
def resume(site: str, dry: bool = typer.Option(False, "--dry", help="the test run only; the site stays paused"),
           force: bool = typer.Option(False, "--force", help="Poshmark: resume though no look has seen the restriction "
                                      "lifted, or posh-restore hasn't been applied")) -> None:
    """WO51: a paused site back — the running poster first fills its next item without publishing (the screenshot to
    the private chat), then posts again when it passes (`--dry`: the test only). WO74 §8 6: Poshmark after a
    restriction only once a look saw it lifted AND `thrift posh-restore --apply` ran (the owner's order) — `--force`
    otherwise; the restriction's record ends here."""
    from thrift_agent import health, poshpace
    if site not in SITES:
        raise typer.BadParameter("poshmark | depop | vinted")
    db = _db()
    if site == "poshmark" and poshpace.restricted(db):
        why = poshpace.resume_refused(db)
        if why and not force:
            raise typer.BadParameter(f"Poshmark: {why}")
        poshpace.end(db)
    if health.owner_resume(db, site, dry=dry):
        print(f"{site}: test run asked — the running poster makes it" + ("" if dry else ", then posting resumes"))
    else:
        print(f"{site} isn't paused")


@app.command()
def canary(make: bool = typer.Option(False, "--make", help="make the canary (again) from a sold item"),
           item: str = typer.Argument(None, help="the item to copy (default: an old sold item with its photos)"),
           check: str = typer.Option(None, "--check", help="ask the running poster for a form check: a site or 'all'"),
           ) -> None:
    """WO52 §3: the canary — a copy of an old sold item the form check (once at night, WO54) fills on every site and never
    publishes. `--make [<item>]` makes it; `--check poshmark|depop|vinted|all` asks the running poster for a check now;
    no option: shows it and each site's last check."""
    from thrift_agent import formcheck
    s, db = settings(), _db()
    if make:
        iid = formcheck.make_canary(s, db, item)
        print(f"canary {iid} made" if iid else "[red]no sold or live item with its photos to copy[/]")
        return
    if check:
        sites = list(formcheck.SITES) if check == "all" else [check]
        formcheck.request(db, sites, "asked by hand")
        print(f"form check asked for {', '.join(sites)} — the running poster makes it on its next turn")
        return
    it = formcheck.canary(db)
    print(f"canary: {it['id']} — {it['note']}" if it is not None else "canary: none yet (made at the first check)")
    for line in formcheck.summary(db):
        print(escape(line))


@app.command()
def doctor() -> None:
    """WO49: the agent's health on one screen — the worker's progress, what waits (iCloud, the local upload intake,
    Azure), the extension, each site, the take-downs still open, today's shares. Read only. Also a reply "doctor" in
    the private chat."""
    from thrift_agent import doctor as doctor_mod
    for line in doctor_mod.report(settings(), _db()):
        print(escape(line))


@app.command("quiet")
def quiet_cmd(status_: bool = typer.Option(False, "--status", help="the quiet hours now: next stop / back at (default)"),
              tick: bool = typer.Option(False, "--tick", help="what the calendar job does now, done now (on the Mac: "
                                                              "deploy/quiet.sh tick; elsewhere: its decision only)"),
              post_now: bool = typer.Option(False, "--post-now", help="lift the quiet hours for today (the twin of "
                                                                      "'post now' in the private chat)"),
              quiet_now: bool = typer.Option(False, "--quiet-now", help="bring them back (the twin of 'quiet now')")) -> None:
    """WO54 §3: the owner's quiet hours (8:30 AM – 2:00 PM America/New_York): the agent does nothing on the Mac then —
    launchd unloads the worker, the poster and both Chromes (deploy/quiet.sh, the calendar job com.thriftagent.quiet),
    and starts them again at 2:00 PM."""
    import subprocess
    import sys
    from thrift_agent import quiet, quietctl
    if sum((tick, post_now, quiet_now)) > 1:
        raise typer.BadParameter("one of --status, --tick, --post-now, --quiet-now")
    s, db = settings(), _db()
    if post_now:
        day = quiet.set_post_now(db)
        beat = quietctl.beat_now(db)                     # thrift-api mirrors it at once (the lead, WO54 §3)
        how = quietctl.after_override(s, db)
        print(f"{quietctl.LIFTED_TEXT} ({day}{f'; {how}' if how else ''}{'' if beat else '; heartbeat not sent'})")
        approve.announce(s, "CLI: quiet hours lifted for today ('post now')")
        return
    if quiet_now:
        had = quiet.clear_override(db)
        beat = quietctl.beat_now(db)
        how = quietctl.after_override(s, db)
        print(f"✓ Quiet hours back{'' if had else ' (they were not lifted)'}{f' — {how}' if how else ''}"
              f"{'' if beat else ' (heartbeat not sent)'}")
        return
    if tick:
        if quietctl.on_mac(s):
            r = subprocess.run(["bash", str(quietctl.QUIET_SH), "tick"], capture_output=True, text=True, timeout=900,
                               check=False)
            print(escape((r.stdout + r.stderr).strip() or "tick done (see ~/thrift/logs/quiet.log)"))
            raise typer.Exit(r.returncode)
        print(f"decision: {quietctl.decide(None, db, s)} (not on the Mac: nothing is stopped or started here)")
        return
    print(escape(quietctl.status_line(None, db, s)))
    print(f"state: {quiet.state(None, db, s)} · platform {sys.platform}")


@app.command()
def status() -> None:
    """What's in the pipeline."""
    db = _db()
    try:                                                  # WO47: the disk and the last cleanup, first
        free, total = cleanup.disk_free(settings())
        last = loads(db.kv_get(cleanup.LAST)) or {}
        print(f"disk: {cleanup.human(free)} free of {cleanup.human(total)}"
              + (f" · last cleanup {str(last.get('at', ''))[:16].replace('T', ' ')} UTC freed "
                 f"{cleanup.human(last.get('freed', 0))}" if last else " · no cleanup yet"))
    except OSError:
        pass
    from thrift_agent import quietctl
    print(escape(quietctl.status_line(None, db)))       # WO54 §3: the owner's quiet hours, next stop / back at
    t = Table("item", "status", "title", "price", "gate", "listings")
    for row in db.conn.execute("SELECT * FROM items ORDER BY created_at DESC LIMIT 30"):
        renders, gate, pr = loads(row["renders"]) or {}, loads(row["gate"]) or {}, loads(row["price"]) or {}
        posts = ", ".join(f"{p['marketplace']}:{p['status']}" for p in db.listings_for(row["id"]))
        title = next(iter(renders.values()), {}).get("title", "")
        t.add_row(row["id"], row["status"], title[:50], str(pr.get("list_price") or ""),
                  gate.get("decision", ""), posts)
    print(t)
    # Per marketplace (WO30): every listing row by status, and a marketplace stopped for this window.
    from thrift_agent import crosslist
    counts = db.counts_by_marketplace()
    if counts:
        print("listings: " + " · ".join(f"{mp} " + ", ".join(f"{st} {n}" for st, n in sorted(counts[mp].items()))
                                        for mp in crosslist.ORDER if mp in counts))
    from thrift_agent import health
    for line in health.summary(db):                    # WO51: a paused site — until its test run passes
        print(f"[red]{escape(line)}[/]")
    from thrift_agent import formcheck
    for line in formcheck.summary(db):                 # WO52 §3: the last form check per site
        print(escape(line))
    link = loads(db.kv_get(crosslist.EXT_LINK)) or {}
    if link:                                           # WO32: the Thrift Chrome's extension, as the poster last saw it
        print(f"extension: {'connected' if link.get('connected') else '[yellow]not connected[/]'} "
              f"(the poster's view at {str(link.get('at', ''))[:16].replace('T', ' ')} UTC)")
    # Shares that haven't become items: waiting for the worker, waiting for the contact-sheet answer, or failed.
    open_batches = db.conn.execute("SELECT * FROM batches WHERE status IN ('new', 'needs_confirm', 'failed') "
                                   "ORDER BY created_at DESC LIMIT 20").fetchall()
    if open_batches:
        bt = Table("batch", "status", "photos", "shared")
        for b in open_batches:
            bt.add_row(b["id"], b["status"], str(b["n_photos"] or ""), b["created_at"][:16].replace("T", " "))
        print(bt)
    for b in db.batches("new"):
        print(f"[yellow]waiting for the worker[/] {b['id']}  (thrift run splits it within ~15 s)")
    for b in db.batches("needs_confirm"):
        print(f"[yellow]awaiting confirm[/] {b['id']}  →  thrift confirm {b['id']} ok")
    for b in db.batches("regroup"):
        print(f"[yellow]wrong photos[/] {b['id']}  →  thrift confirm {b['id']} \"<fix>\"  (12>2 | split 7 | merge 2 3 | "
              f"drop 7 | ok)")
    # Groupings taken without the owner (segmentation.auto_confirm, WO20b) that the code had doubts about: kept here,
    # never sent. [Wrong photos] on a card (or thrift confirm while it is reopened) fixes one.
    for b in db.conn.execute("SELECT * FROM batches WHERE status='split' AND reasons IS NOT NULL AND reasons != '[]' "
                             "ORDER BY created_at DESC LIMIT 5"):
        if (loads(b["segmentation"]) or {}).get("auto_accepted"):
            print(f"[dim]grouping accepted with doubts[/] {b['id']}: " + escape("; ".join(loads(b["reasons"]))))
    for b in db.batches("failed"):
        err = pipeline.last_error(db, b["id"])
        print(f"[red]failed batch[/] {b['id']}  →  thrift requeue {b['id']}"
              + (f"\n    {escape(err[:200])}" if err else ""))
    for it in db.items("awaiting_condition"):
        print(f"[yellow]brand new or worn?[/] {it['id']}  →  thrift condition {it['id']} nwt|like_new|good")
    for it in db.items("awaiting_price"):
        print(f"[yellow]awaiting price[/] {it['id']}  →  thrift price {it['id']} <amount>")
    for it in db.items("needs_owner"):                 # parked by a poster from before WO27 (it asks nothing now)
        print(f"[yellow]needs owner[/] {it['id']}  →  thrift requeue {it['id']} (retry as it is; the poster now guesses)")
    # The owner's Telegram queue (WO20): one open question at a time, the rest in order behind it.
    queue = approve.queue(db)
    if queue:
        row = approve.open_message(db, settle=False)
        is_open = f"{row['kind']} {row['ref']}" if row else "nothing"
        print(f"[cyan]Telegram[/] open: {is_open}; {len(queue)} in the queue, next: "
              + ", ".join(f"{k} {r}" for k, r in queue[:4]) + (" …" if len(queue) > 4 else ""))
    print(f"worker inbox scan: {db.kv_get(SCAN_KEY) or 'never'}")
    # The daily window (WO28): the poster as it last said, and the window's status message.
    p = daily.poster_now(db)
    state = ("not running" if not p.running else ("LIVE" if p.live else "dry-run")
             + (f", publishing {p.busy}" if p.busy else "") + (f", next at {p.next_at:%H:%M} UTC" if p.next_at else "")
             + (f", paused: {p.paused}" if p.paused else ""))
    print(f"poster: {state}")
    st = loads(db.kv_get(daily.STATUS_KEY)) or {}
    if st.get("text"):
        print(f"window: {escape(st['text'])}")
    _status_sales(db)


def _status_sales(db) -> None:
    """WO33: the sales API as this Mac sees it — reachable, its mode, open sales, take-downs, Gmail's last heartbeat."""
    from thrift_agent import sales
    client = sales.api()
    pending = sales.pending_count(db)
    if client is None:
        print("sales tracking: off (THRIFT_API_URL / THRIFT_API_KEY not in .env)")
        return
    try:
        h = client.get("/health")
    except sales.ApiError as e:
        print(f"[yellow]sales API: not reachable[/] ({escape(str(e))}) · take-downs pending here: {pending}")
        return
    beats = h.get("heartbeats") or {}
    gmail = beats.get("gmail") if isinstance(beats.get("gmail"), str) else (beats.get("gmail") or {}).get("last_seen")
    print(f"sales API: reachable · mode {h.get('mode')} · open sales {h.get('open_sales', '?')} · take-downs pending "
          f"here {pending} · Gmail's last heartbeat {gmail or 'never'}")
    from thrift_agent import orders
    swept = orders.last_sweeps(db)
    print("orders read on the sites (WO38): " + " · ".join(
        f"{orders.LABEL[mp]} {swept[mp][:16].replace('T', ' ') + ' UTC' if mp in swept else 'never'}"
        for mp in orders.SITES))


@app.command()
def show(item_id: str) -> None:
    """Print an item's facts, price, gate and renders, and its listing on each marketplace (WO30)."""
    db = _db()
    row = db.item(item_id)
    if row is None:
        raise typer.BadParameter(f"unknown item {item_id}")
    print(json.dumps({k: loads(row[k]) for k in ("facts", "price", "gate", "renders")}, indent=1))
    t = Table("marketplace", "status", "price", "url", "listing id", "attempts", "error")
    for mp in ("poshmark", "depop", "vinted", "ebay"):
        r = db.listing(item_id, mp)
        if r is None and mp == "ebay":
            continue                                   # WO57: eBay's row only once the item has one
        t.add_row(mp, *(["—"] * 6) if r is None else
                  (r["status"], str(r["price"] or ""), r["url"] or "", r["listing_id"] or "", str(r["attempts"]),
                   escape((r["error"] or "")[:80])))
    print(t)
    for mp in ("depop", "vinted", "ebay"):
        if (r := db.listing(item_id, mp)) is not None and r["fields_json"]:
            print(f"{mp} fields: " + escape(json.dumps(loads(r["fields_json"]), ensure_ascii=False)[:1500]))


@app.command()
def crosslist(item_id: str = typer.Argument(None, metavar="[ITEM]"),
              dry_run: bool = typer.Option(False, "--dry-run", help="Fill the forms, screenshot to the ops chat, "
                                                                    "publish nothing (with --backfill: only list)"),
              backfill: bool = typer.Option(False, "--backfill", help="Queue every item still live on Poshmark"),
              check_login: bool = typer.Option(False, "--check-login", help="Open the sell pages in the Thrift "
                                                                            "Chrome: logged in? (WO32)"),
              one_by_one: bool = typer.Option(False, "--one-by-one", help="--dry-run: the sites one after another "
                                                                          "(the old way), not together (WO33)"),
              hand_listed: bool = typer.Option(False, "--hand-listed", help="Read the Depop and Vinted shops: which "
                                               "of our items she already listed by hand? The list goes to the ops "
                                               "chat; nothing is recorded (WO33)"),
              apply: str = typer.Option(None, "--apply", metavar="1,2", help="--hand-listed: record the numbers the "
                                        "owner confirmed (the row posted with her listing's address)"),
              mp: str = MARKETPLACE) -> None:
    """Cross-list on Depop and Vinted (WO30). `thrift crosslist <item>` queues an item already live on Poshmark;
    `--dry-run <item>` fills both forms (the running poster does it between listings), the screenshots and the mapped
    fields go to the ops chat, nothing is published; `--backfill` queues every item still live on Poshmark (checked
    first), oldest first — the poster takes 25 a day per marketplace (`--dry-run`: only lists them)."""
    from thrift_agent import crosslist as cl
    s, db = settings(), _db()
    mps = [mp] if mp else cl.enabled(s)
    bad = [m for m in mps if m not in cl.enabled(s)]
    if bad:
        raise typer.BadParameter(f"{', '.join(bad)}: not enabled, or its catalog doesn't load (thrift catalogs check)")
    if hand_listed:
        from thrift_agent import handlisted
        if apply:
            numbers = [int(x) for x in re.findall(r"\d+", apply)]
            for line in handlisted.apply(db, numbers):
                print(escape(line))
            return
        if daily.poster_now(db).running:
            raise typer.BadParameter("the poster is running (it holds the extension's bridge): stop it first — "
                                     "bash deploy/services.sh stop poster")
        if not s.is_prod:
            raise typer.BadParameter("the dev machine never opens the marketplaces: run it on the Mac")
        shops = asyncio.run(_shop_listings(s, [m for m in mps if m in ("depop", "vinted")]))
        items = []
        for it in db.conn.execute("SELECT * FROM items WHERE status NOT IN ('dropped')").fetchall():
            render = (loads(it["renders"]) or {}).get("poshmark") or {}
            items.append({"id": it["id"], "title": render.get("title") or "", "brand": render.get("brand") or "",
                          "size": render.get("size") or "", "price": it["owner_price"] or render.get("price")})
        ours = {r["url"] for r in db.conn.execute("SELECT url FROM listings WHERE url IS NOT NULL").fetchall()}
        found = handlisted.candidates(items, shops, ours)
        handlisted.save(db, found)
        text = handlisted.message(found, {m: len(v) for m, v in shops.items()})
        notify.say(text)
        print(escape(text))
        return
    if check_login:
        from thrift_agent.post import runner
        if daily.poster_now(db).running:
            runner.request_check_login(db, mps)
            print(f"[green]asked[/] the running poster to open the sell pages of {', '.join(mps)} in the Thrift Chrome: "
                  "the answer goes to the ops chat")
            return
        if not s.is_prod:
            raise typer.BadParameter("the dev machine never opens the marketplaces: run it on the Mac")
        for line in asyncio.run(_check_logins(s, db, mps)):
            print(escape(line))
        return
    if backfill:
        rows = cl.backfill(s, db, mps, check=not s.get("crosslist.skip_live_check", False), dry=dry_run)
        for iid, verdict in rows:
            print(f"{'[green]' if verdict.startswith(('queued', 'would')) else '[yellow]'}{iid}[/] {escape(verdict)}")
        caps = ", ".join(f"{m} {cl.daily_cap(s, m)}" for m in mps)
        print(f"{sum(v.startswith(('queued', 'would')) for _, v in rows)} of {len(rows)} "
              f"{'would be ' if dry_run else ''}queued; the poster takes {caps} a day")
        return
    if not item_id:
        raise typer.BadParameter("give an item, or --backfill")
    if db.item(item_id) is None:
        raise typer.BadParameter(f"unknown item {item_id}")
    posh = db.listing(item_id, "poshmark")
    if posh is None or posh["status"] != "posted":
        raise typer.BadParameter(f"{item_id} isn't live on Poshmark: cross-listing follows Poshmark")
    if dry_run:
        from thrift_agent.post import runner
        if daily.poster_now(db).running:
            runner.request_dry_run(db, item_id, mps)
            print(f"[green]asked[/] the running poster for a dry run of {item_id} on {', '.join(mps)}: it fills the "
                  "forms between listings and sends the screenshots and the fields to the ops chat")
            return
        if not s.is_prod:
            raise typer.BadParameter("the dev machine never opens the marketplaces: run it on the Mac")
        asyncio.run(_crosslist_dry_run(s, db, item_id, mps, together=not one_by_one and s.get("poster.parallel", True)))
        return
    queued = cl.queue(s, db, item_id, mps, why="thrift crosslist")
    print(f"[green]queued[/] {item_id}: {', '.join(queued)}" if queued else
          f"{item_id}: already has a row on {', '.join(mps)} (thrift requeue {item_id} --marketplace <m>)")


async def _shop_listings(s, mps: list[str]) -> dict[str, list[dict]]:
    """Her Depop and Vinted shops read through the Thrift Chrome's extension (this process's bridge: the poster
    stopped). {site: [{url, text}]}."""
    from thrift_agent.post import runner
    ps = {mp: p for mp, p in runner.posters(s).items() if mp in mps and getattr(p, "driver", "") == "extension"}
    b, _ = await runner.open_bridge(s, None, ps, watch=False, strict=True)
    try:
        out = {}
        for mp, p in ps.items():
            await runner.connect_extension(b, p)
            out[mp] = await p.shop_listings()
            print(f"{mp}: {len(out[mp])} listings in the shop")
        return out
    finally:
        await runner.close_bridge(b, None)


async def _check_logins(s, db, mps: list[str]) -> list[str]:
    from thrift_agent.post import runner
    ps = {mp: p for mp, p in runner.posters(s).items() if mp in mps and getattr(p, "driver", "") == "extension"}
    b, _ = await runner.open_bridge(s, None, ps, watch=False)
    try:
        if b is None or not ps:
            return ["no extension-driven marketplace to check (or the bridge didn't start: see the ops chat)"]
        if not await next(iter(ps.values())).wait_connected(120):
            return ["the Thrift Chrome extension didn't connect in 2 minutes — is the Thrift Chrome open?"]
        return await runner.check_logins(db, ps, list(ps))
    finally:
        await runner.close_bridge(b, None)


async def _crosslist_dry_run(s, db, iid: str, mps: list[str], together: bool = False) -> None:
    """The dry run in this process (the poster isn't running): the Thrift Chrome's extension through a bridge here
    (WO32), or the poster's Chrome profile for a Playwright-driven marketplace; the forms filled, nothing saved.
    `together` (WO33): the extension's sites at the same time, each in its own window — the parallel poster's way;
    else one after another. Each site's time and the whole run's are printed."""
    import time as _time

    from thrift_agent.post import runner
    from thrift_agent.post.base import open_browser
    ps = {mp: p for mp, p in runner.posters(s).items() if mp in mps}
    b, _ = await runner.open_bridge(s, None, ps, watch=False)
    pw = ctx = None
    took: dict[str, float] = {}

    async def one(mp: str) -> None:
        tag = f"{mp}: " if together else "  "
        if not together:
            print(f"{mp}:")
        t0 = _time.monotonic()
        out = await runner.run_cross(s, db, ps, ctx, iid, mp, dry=True, request=True,
                                     progress=lambda line: print(f"{tag}{line}", flush=True))
        took[mp] = _time.monotonic() - t0
        print(f"{mp}: {out.status if out else 'not done (see the ops chat)'} in {took[mp]:.1f} s"
              + (f" — {out.error}" if out and out.error else "")
              + (f" — {out.screenshot}" if out and out.screenshot else ""))
    try:
        if runner.uses_browser(ps):
            pw, ctx = await open_browser(s.path("chrome_profile"), s["schedule"]["timezone"])
        ready = []
        for mp in mps:
            if mp not in ps:
                print(f"{mp}: off (see the ops chat)")
                continue
            if getattr(ps[mp], "driver", "") == "extension":
                try:
                    await runner.connect_extension(b, ps[mp])          # seconds; past 30 s it says why (WO32b)
                except RuntimeError as e:
                    print(f"{mp}: {e}")
                    continue
            ready.append(mp)
        t0 = _time.monotonic()
        ext = [mp for mp in ready if getattr(ps[mp], "driver", "") == "extension"]
        if together and len(ext) > 1:
            await asyncio.gather(*(one(mp) for mp in ext))
            for mp in ready:
                if mp not in ext:
                    await one(mp)
        else:
            for mp in ready:
                await one(mp)
        if len(took) > 1:
            print(f"all: {_time.monotonic() - t0:.1f} s {'together' if together else 'one after another'} "
                  f"(the sites' own times add up to {sum(took.values()):.1f} s)")
    finally:
        if ctx is not None:
            await ctx.close()
            await pw.stop()
        await runner.close_bridge(b, None)


# ---------------------------------------------------------------- WO33: sales, take-downs, the API

sales_app = typer.Typer(help="Sales tracked by thrift-api (WO33): open, unmatched or all; `match` links one to an item")
app.add_typer(sales_app, name="sales")
api_app = typer.Typer(help="thrift-api, the sales tracking's Azure Function (WO33)")
app.add_typer(api_app, name="api")


def _api_or_exit():
    from thrift_agent import sales
    client = sales.api()
    if client is None:
        print("[red]sales tracking is off[/]: add THRIFT_API_URL and THRIFT_API_KEY to .env")
        raise typer.Exit(1)
    return client


@sales_app.callback(invoke_without_command=True)
def sales_list(ctx: typer.Context, open_: bool = typer.Option(False, "--open", help="unshipped sales (the default)"),
               unmatched: bool = typer.Option(False, "--unmatched", help="sales that matched no item"),
               all_: bool = typer.Option(False, "--all", help="every sale")) -> None:
    """The sales thrift-api found in the marketplace emails."""
    if ctx.invoked_subcommand:
        return
    from thrift_agent import sales
    client = _api_or_exit()
    state = "unmatched" if unmatched else "all" if all_ else "open"
    try:
        rows = client.get("/sales", {"state": state}).get("sales") or []
    except sales.ApiError as e:
        print(f"[red]the API didn't answer[/]: {escape(str(e))}")
        raise typer.Exit(1) from None
    t = Table("sale", "site", "title", "$", "sold", "ship by", "shipped", "status", "item")
    for r in rows:
        t.add_row(str(r.get("id")), str(r.get("marketplace")), escape(str(r.get("title_seen") or r.get("title") or ""))[:40],
                  str(r.get("price") or ""), str(r.get("sold_at") or "")[:10], str(r.get("ship_by") or ""),
                  str(r.get("shipped_at") or "")[:10], str(r.get("status")), str(r.get("item_id") or ""))
    print(t if rows else f"no {state} sales")


@sales_app.command("match")
def sales_match(sale_id: str, item_id: str) -> None:
    """Link an unmatched sale to its item — then its take-downs follow."""
    from thrift_agent import sales
    client = _api_or_exit()
    try:
        out = client.post(f"/sales/{sale_id}/match", {"item_id": item_id})
    except sales.ApiError as e:
        print(f"[red]not matched[/]: {escape(str(e))}")
        raise typer.Exit(1) from None
    print(f"[green]matched[/] {sale_id} → {item_id}: {escape(json.dumps(out)[:300])}")


@app.command()
def delist(run: bool = typer.Option(False, "--run", help="do the pending take-downs now (the poster stopped)"),
           verify: bool = typer.Option(False, "--verify", help="record a site's take-down control without using it"),
           marketplace: str = typer.Option(None, "--marketplace", help="poshmark | depop | vinted (--verify)"),
           url: str = typer.Option(None, "--url", help="the listing to look at (--verify)"),
           practice: bool = typer.Option(False, "--practice", help="Depop: the bin, the window recorded, Cancel — "
                                                                   "never Delete listing (WO33)"),
           item: str = typer.Option(None, "--item", help="the owner's take-down of this item's listing "
                                                         "(--marketplace poshmark: Not For Sale)")) -> None:
    """Take-downs (WO33): reversible only — Poshmark Not for Sale, Depop Mark as sold, Vinted Hide. On the Mac, with
    the poster service stopped (the running poster does them by itself between listings)."""
    from thrift_agent.post import takedown
    s = settings()
    if not s.is_prod:
        raise typer.BadParameter("take-downs run on the Mac only (machine_role: prod)")
    if item:
        db = _db()
        if db.item(item) is None:
            raise typer.BadParameter(f"unknown item {item}")
        for line in asyncio.run(takedown.take_down(s, db, item, marketplace or "poshmark")):
            print(escape(line))
        return
    if practice:
        if marketplace != "depop" or not url:
            raise typer.BadParameter("--practice is for Depop: --marketplace depop --url <listing>")
        print(asyncio.run(takedown.practice(s, _db(), url)))
        return
    if verify:
        if marketplace not in takedown.SITES or not url:
            raise typer.BadParameter("--verify needs --marketplace poshmark|depop|vinted and --url <listing>")
        print(asyncio.run(takedown.verify(s, _db(), marketplace, url)))
        return
    if not run:
        raise typer.BadParameter("say --run (do the pending take-downs), --verify (record a control) or --item <item> "
                                 "(the owner's take-down of one listing)")
    for line in asyncio.run(takedown.run_pending(s, _db())):
        print(escape(line))


@app.command("hand-edits")
def hand_edits(scan: bool = typer.Option(False, "--scan", help="every listing whose title / brand / description on its "
                                         "site isn't ours: her hand edits (nothing changed)"),
               apply: bool = typer.Option(False, "--apply", help="those made the items' own: brought to the other "
                                          "sites, kept on every relist, each said privately"),
               item: str = typer.Option(None, "--item", help="only this item")) -> None:
    """The owner's rule (2026-11-27): her hand edit of a listing's title, brand or description on any site is the
    item's own. The photo check takes them by itself (settings `hand_edits.enabled`); this reads every live listing
    now — Poshmark's public pages (one GET each), Vinted's and Depop's shop lists as the poster's last bulk read kept
    them."""
    from thrift_agent import handedits
    if scan == apply:
        raise typer.BadParameter("one of --scan, --apply")
    s, db = settings(), _db()
    found = [d for d in handedits.scan(s, db) if not item or d["item"] == item]
    for d in found:
        what = "; ".join(f"{k}: {str(v)[:90]!r}" for k, v in d["found"].items())
        print(escape(f"{d['item']} {d['site']}: {what}"))
        if apply:
            done = handedits.adopt(s, db, db.listing(d["item"], d["site"]), d["found"])
            print(escape(f"  → the item's own; edits on {', '.join(done.get('to') or []) or 'no other site'}"
                         + (f"; relist again on {', '.join(done['relist_again'])}" if done.get("relist_again") else "")))
    print(f"{len(found)} hand edit{'s' if len(found) != 1 else ''}" + (" taken" if apply else " found (nothing changed)"))


@app.command("cover-fix")
def cover_fix(items: list[str] = typer.Argument(..., help="the items whose live covers are fixed"),
              marketplace: list[str] = typer.Option(None, "--marketplace", help="poshmark | depop | vinted (repeat)"),
              photo: int = typer.Option(None, "--photo", help="her Nth photo of the item (from 1) as the cover"),
              dry_run: bool = typer.Option(False, "--dry-run", help="moved on the edit page, never saved")) -> None:
    """WO37: a live listing's cover fixed on each site's edit page — the right photo first, nothing else changed
    (Depop / Vinted: moved first; Poshmark: replaced, the old cover's photo put in its place). The poster stopped;
    Poshmark in the GUI session: bash deploy/gui_once.sh cover-fix <item> --marketplace poshmark."""
    from thrift_agent import coverfix
    s = settings()
    if not s.is_prod:
        raise typer.BadParameter("cover fixes run on the Mac only (machine_role: prod)")
    if bad := [m for m in marketplace or [] if m not in coverfix.SITES]:
        raise typer.BadParameter(f"unknown marketplace {bad[0]}")
    db = _db()
    for iid in items:
        try:
            lines = asyncio.run(coverfix.fix(s, db, iid, list(marketplace or []) or None, photo, dry_run))
        except ValueError as e:
            print(f"[red]{escape(iid)}[/]: {escape(str(e))}")
            continue
        for line in lines:
            print(f"{escape(iid)} {escape(line)}")


@app.command("price-drop")
def price_drop_cmd(list_: bool = typer.Option(False, "--list", help="each live item's cut (its date, made, or why "
                                                                    "none) and its 30-day relist's date"),
                   skip: str = typer.Option(None, "--skip", help="this item never drops (the twin of 'no drop')"),
                   dry_run: str = typer.Option(None, "--dry-run", help="the item's next price filled in on each "
                                                                       "site's edit page, never saved"),
                   now: str = typer.Option(None, "--now", help="the item's cut made now"),
                   retry: str = typer.Option(None, "--retry", help="a site: its cuts waiting after a failure are tried "
                                             "at its next idle turn (after a fix), not 6 hours later"),
                   refused: str = typer.Option(None, "--refused", help="with --retry: only those whose failure "
                                               "says these words")) -> None:
    """WO71: the automatic price drop — ONE 10% cut on every site 14 days after an item is live on all of them, never
    a second; at day 30 it is listed again as new at her own price (relistcycle) and the cycle starts over. --dry-run
    and --now are done by the running poster (its next idle turn on each site)."""
    from thrift_agent import pricedrop
    s, db = settings(), _db()
    if sum(map(bool, (list_, skip, dry_run, now, retry))) != 1:
        raise typer.BadParameter("one of --list, --skip <item>, --dry-run <item>, --now <item>, --retry <site>")
    if retry:
        items = pricedrop.retry_now(db, retry.strip().lower(), refused)
        print(escape(f"{len(items)} cut{'s' if len(items) != 1 else ''} on {retry} tried at its next idle turn: "
                     + (", ".join(items) or "none waiting")))
        return
    if list_:
        from thrift_agent import relistcycle
        pricedrop.plan(db, hold=not relistcycle.cuts_on(s))          # WO71: the cut waits for the cycle's switch
        for line in pricedrop.listing_text(db) or ["no live item"]:
            print(escape(line))
        return
    iid = skip or dry_run or now
    if db.item(iid) is None:
        raise typer.BadParameter(f"unknown item {iid}")
    name = crosslist_name(db, iid)
    if skip:
        n = pricedrop.exclude(db, iid)
        db.log(iid, "price_drop_excluded", {"by": "cli"})
        notify.say(f"✓ No price drops for {name}" + (" (the drop under way called off)" if n else ""))
        print(escape(f"{iid}: no price drops" + (f" ({n} open called off)" if n else "")))
        return
    if not s.is_prod:
        raise typer.BadParameter("price drops are made on the Mac only (machine_role: prod)")
    if dry_run:
        sites = pricedrop.dry_rows(db, dry_run)
        print(escape(f"{iid}: dry run queued for {', '.join(sites) or 'no live site'} — the running poster fills "
                     "each edit page (nothing saved); the screenshots go to failed/shots, a line to the ops chat"))
        return
    if why := pricedrop.why_not(db, db.item(iid)):
        raise typer.BadParameter(f"{iid} gets no drop: {why}")
    started = pricedrop.plan(db, item=iid, force=True)
    print(escape(f"{iid}: " + (f"{started[0].split(':')[1]} started — the running poster makes it on each site"
                               if started else "no cut to make (its one cut is made already, or it isn't live on all "
                                               "its sites yet)")))


def crosslist_name(db, iid: str) -> str:
    from thrift_agent import crosslist
    return crosslist.item_name(db, iid)


@app.command("recategorize")
def recategorize_cmd(item: str, path: str = typer.Argument(..., help='e.g. "Men > Shoes > Sneakers"'),
                     dry_run: bool = typer.Option(False, "--dry-run", help="each site's edit page filled, never saved"),
                     now: bool = typer.Option(False, "--now", help="the change made on each site by the running "
                                                                   "poster"),
                     list_: bool = typer.Option(False, "--list", help="the edits queued and done")) -> None:
    """WO43: a listed item's department / category changed on every site it is on (live 2026-10-17: the On
    Cloudsurfer Max sneakers, men's, listed under Women). The item's record follows at once; the running poster
    makes the change on each site on its next idle turn (Poshmark: the edit page's category and size menus, Update,
    List This Item; Depop / Vinted: the extension's "fields" job, Save once), then reads the site to confirm."""
    from thrift_agent import edits
    s, db = settings(), _db()
    if list_:
        for line in edits.listing_text(db) or ["no edits"]:
            print(escape(line))
        return
    if db.item(item) is None:
        raise typer.BadParameter(f"unknown item {item}")
    if sum(map(bool, (dry_run, now))) != 1:
        raise typer.BadParameter("one of --dry-run, --now")
    parts = [p.strip() for p in re.split(r"\s*[>›/]\s*", path) if p.strip()]
    if not parts:
        raise typer.BadParameter('give the path, e.g. "Men > Shoes > Sneakers"')
    dept = parts[0] if parts[0] in ("Women", "Men", "Kids", "Home") else None
    rest = parts[1:] if dept else parts
    target = {"department": dept, "category": rest[0] if rest else None, "subcategory": rest[1] if len(rest) > 1 else None}
    if not s.is_prod:
        raise typer.BadParameter("listing edits are made on the Mac only (machine_role: prod)")
    out = edits.recategorize(s, db, item, target, dry=dry_run)
    name = crosslist_name(db, item)
    where = ", ".join(out["sites"]) or "no live site"
    print(escape(f"{item}: {edits.path_text(out['placed'])} — {'dry run' if dry_run else 'queued'} for {where}"
                 + (f"; skipped: {out['skipped']}" if out["skipped"] else "")))
    notify.say(f"{'Dry run: ' if dry_run else ''}{name} → {edits.path_text(out['placed'])} on {where}"
               + (f" (skipped: {', '.join(f'{k}: {v}' for k, v in out['skipped'].items())})" if out["skipped"] else "")
               + " — the running poster does it on each site's next idle turn")


@app.command("late")
def late_cmd(take: list[str] = typer.Option(None, "--take", help="batch id(s) whose archive folder holds photos that "
                                                                   "came late: taken now, where they are"),
             item: str = typer.Option(None, "--add-to", help="with --file: the photos added to this item"),
             file: list[str] = typer.Option(None, "--file", help="photo file(s) to add to --add-to's item"),
             dry_run: bool = typer.Option(False, "--dry-run", help="the live listings' photo edits queued as dry "
                                                                   "runs: the edit pages filled, never saved"),
             queue_edits: str = typer.Option(None, "--queue-edits", help="this item's live listings get the photos "
                                                                          "they lack (after a dry run): one photos "
                                                                          "edit per site")) -> None:
    """WO45 §6: late photos. --take <batch>: the archive folder's photos that aren't the batch's are taken now as a
    batch of their own (the worker compares them with the share's items: a photo of an item already made joins it —
    its card, its live listings —, the rest become items). --add-to <item> --file <photo>…: these photos added to the
    item directly (its record, its card; one "photos" edit per live site). --dry-run (§11: a dry run first): the
    edits fill the edit pages and never save. Without options: what the last looks did."""
    from thrift_agent import pipeline
    s, db = settings(), _db()
    if queue_edits:
        from thrift_agent import edits
        it = db.item(queue_edits)
        if it is None:
            raise typer.BadParameter(f"unknown item {queue_edits}")
        photos = ((loads(it["renders"]) or {}).get("poshmark") or {}).get("photos") or []
        queued = []
        for row in db.listings_for(queue_edits):
            if row["status"] != "posted" or not row["url"]:
                continue
            fields = loads(row["fields_json"]) or {}
            had = len(fields.get("photos") or []) or (int(row["photos_live"]) if row["photos_live"] else 0)
            if not had and row["marketplace"] == "poshmark":
                had = int(row["photos_live"] or 0)
            rows = edits.queue_photos(s, db, queue_edits, row["marketplace"], [str(p) for p in photos[had:]], had,
                                      dry=dry_run)
            queued += [f"{row['marketplace']} ({len(photos) - had} photos after {had})" for _ in rows]
        db.conn.commit()
        print(escape(f"{queue_edits}: " + ("; ".join(queued) if queued else "nothing to add")
                     + (" (dry runs)" if queued and dry_run else "")))
        return
    if item or file:
        if not (item and file):
            raise typer.BadParameter("--add-to needs --file, and --file needs --add-to")
        paths = [Path(f) for f in file]
        if missing := [str(p) for p in paths if not p.is_file()]:
            raise typer.BadParameter(f"not a file: {', '.join(missing)}")
        from thrift_agent import photomem
        keys = {p.name: photomem.keys_of(p) for p in paths}
        out = pipeline.add_photos_to_item(s, db, item, paths, keys, dry=dry_run)
        db.conn.commit()
        print(escape(f"{item}: {out.get('added', 0)} photos added"
                     + (f"; edits queued on {', '.join(out['edits'])}" if out.get("edits") else "")
                     + (" (dry runs)" if out.get("edits") and dry_run else "")
                     + (f" — {out['why']}" if out.get("why") else "")))
        return
    if take:
        for bid in take:
            if db.batch(bid) is None:
                raise typer.BadParameter(f"unknown batch {bid}")
        pipeline.DRY_EDITS = dry_run
        done = pipeline.late_photos(s, db, force=list(take))
        db.conn.commit()
        print(escape("\n".join(done) if done else "nothing late in those folders"))
        return
    for e in db.conn.execute("SELECT ts, ref, detail FROM events WHERE kind IN ('late_photos', 'photos_attached', "
                             "'photos_added') ORDER BY ts DESC LIMIT 20"):
        print(escape(f"{e['ts']} {e['ref']}: {(e['detail'] or '')[:160]}"))


@app.command("replay")
def replay_cmd(case: Path = typer.Argument(None, help="a golden case folder (shares/, expected.yaml, answers.json) "
                                                      "or one share folder"),
               golden: bool = typer.Option(False, "--golden", help="every case under private/tests/golden"),
               record: bool = typer.Option(False, "--record", help="ask the model where no answer is recorded and "
                                                                   "keep it (Opus calls)"),
               card: bool = typer.Option(False, "--card", help="each card to the owner's private chat, marked 🧪"),
               work: Path = typer.Option(None, "--work", help="the scratch folder (default: var/replay/<case>)")
               ) -> None:
    """WO45 §10: a saved share through the whole path in a scratch workspace — the memory, the grouping, the items —
    with the model's answers recorded once and replayed after, compared with expected.yaml. Nothing posts; the live
    database isn't touched."""
    from thrift_agent import replay
    s = settings()
    targets = replay.cases() if golden else ([case] if case is not None else [])
    if not targets:
        raise typer.BadParameter("a case folder, or --golden with private/tests/golden present")
    send = None
    if card:
        bot = approve.ops_bot_for(s)
        if bot is None:
            raise typer.BadParameter("--card needs the private chat (telegram.ops_chat_id)")

        def send(iid, caption, cover):
            text = f"🧪 REPLAY — nothing will be listed\n{caption}"
            bot.send_photo(cover, text, []) if cover.is_file() else bot.send_message(text, [])
    failed = 0
    for target in targets:
        where = work or (config.ROOT / "var" / "replay" / target.name)
        out = replay.run(s, target, where, record=record, card=send)
        print(escape(f"{target.name}:\n{replay.summary(out)}"))
        failed += bool(out["mismatches"])
    if failed:
        raise typer.Exit(code=1)


@app.command("cleanup")
def cleanup_cmd(dry_run: bool = typer.Option(False, "--dry-run", help="Show what the policy would remove; remove nothing."),
                sizes_only: bool = typer.Option(False, "--sizes", help="Only measure thrift's folders and the disk.")) -> None:
    """WO47: the owner's photo storage policy — one copy of each photo, no duplicates, sold and failed shares gone.
    Runs once a day from the worker; here by hand (see what it would do with --dry-run)."""
    s, db = settings(), _db()
    z = cleanup.sizes(s)
    free, total = cleanup.disk_free(s)
    print(f"disk: {cleanup.human(free)} free of {cleanup.human(total)}")
    print(f"archive {cleanup.human(z['archive'])} (iCloud Drive) · inbox {cleanup.human(z['inbox'])} (iCloud Drive) · "
          f"work copies {cleanup.human(z['work_items'])} · prep copies {cleanup.human(z['work_all'])} · upload staging "
          f"{cleanup.human(z['staging'])} · evidence {cleanup.human(z['shots'])} · database {cleanup.human(z['db'])}")
    if sizes_only:
        return
    out = cleanup.run(s, db, dry=dry_run, say=not dry_run)
    for r in out["removals"]:
        what = f"{r.ref or 'other'}, {len(r.files)} file{'s' if len(r.files) != 1 else ''}" if r.kind == "evidence" \
            else Path(r.path).name
        print(f"  {'would remove' if dry_run else 'removed'} [{r.kind}] {what} ({cleanup.human(r.bytes)}): "
              f"{escape(r.why)}")
    for f in out["failures"]:
        print(f"  [red]not removed[/] {Path(f['path']).name}: {escape(f['error'])}")
    for note in out["notes"]:
        print(f"  kept: {escape(note)}")
    print(f"{'would free' if dry_run else 'freed'} {cleanup.human(out['freed'])} in {out['removed']} removal"
          f"{'s' if out['removed'] != 1 else ''}" + (f"; {out['failed']} failed" if out["failed"] else ""))


@app.command("shares")
def shares_cmd(day: str = typer.Option(None, "--day", help="YYYY-MM-DD (default: today)"),
               all_: bool = typer.Option(False, "--all", help="every share in the ledger, newest first")) -> None:
    """WO45 §3: the share ledger — each share's steps (received → complete → grouped → carded) and its outcome."""
    from thrift_agent import shares
    db = _db()
    rows = (db.conn.execute("SELECT * FROM shares ORDER BY id DESC LIMIT 200").fetchall() if all_
            else shares.today(db, day))
    lines = shares.lines(db, rows)
    print(escape("\n".join(lines) if lines else "no shares that day"))


@app.command("photos")
def photos_cmd(forget: str = typer.Option(None, "--forget", help="clear this item's photos from the memory, so a "
                                                                 "re-share of them is processed again")) -> None:
    """WO43: the photo memory (30 days). --forget <item>: she really wants to start the item over."""
    from thrift_agent import photomem
    db = _db()
    if not forget:
        n = db.conn.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
        print(f"{n} photos remembered (30 days)")
        return
    if db.item(forget) is None:
        raise typer.BadParameter(f"unknown item {forget}")
    n = photomem.forget(db, forget)
    db.conn.commit()
    db.log(forget, "photos_forgotten", {"rows": n})
    print(escape(f"{forget}: {n} photos forgotten — a re-share of them is processed again"))


@app.command("orders")
def orders_cmd(probe: bool = typer.Option(False, "--probe", help="WO38 §1: each site's sold orders read and saved, "
                                                                 "scrubbed of buyer data"),
               sweep: bool = typer.Option(False, "--sweep", help="WO38 §2: each site's orders read now and sent to the "
                                                                 "API (the poster stopped)"),
               marketplace: list[str] = typer.Option(None, "--marketplace", help="poshmark | depop | vinted (repeat)"),
               read_sales: bool = typer.Option(False, "--read-sales", help="WO72: every open sale's own page read by the "
                                                                          "running poster at its next idle turns"),
               table: bool = typer.Option(False, "--table", help="WO72: every open sale — its status, read how, when"),
               send: bool = typer.Option(False, "--send", help="with --table: also to the private chat")
               ) -> None:
    """WO38: the sites' sold orders, READ ONLY — nothing on their pages is clicked. --probe, the diagnostic: each site's
    sold-orders page read (Depop and Vinted in the Thrift Chrome's "Orders" window, Poshmark in a page of its own), the
    JSON it loaded read again and scrubbed (no buyer names, addresses or tracking numbers), saved to
    <control>/orders_probe/<site>.json. The poster stopped; with Poshmark in the GUI session:
    bash deploy/gui_once.sh orders --probe. WO72: --read-sales (the poster running: each open sale's own page —
    Vinted's transaction, Depop's receipt, Poshmark's order page — one at a time on its idle turns); --table [--send]."""
    from thrift_agent import orders, salestatus
    s = settings()
    if not s.is_prod:
        raise typer.BadParameter("the orders are read on the Mac only (machine_role: prod)")
    sites = list(marketplace or []) or ["poshmark", "depop", "vinted"]
    if bad := [m for m in sites if m not in orders.SITES]:
        raise typer.BadParameter(f"unknown marketplace {bad[0]}")
    if read_sales or table:
        db = _db()
        if read_sales:
            asked = salestatus.request_all(db, sites)
            print(f"asked the running poster to read every open sale's own page on {', '.join(asked)} at its next idle "
                  "turns (read only; a sale read in the last 6 hours waits until they are up — WO74) — `thrift orders "
                  "--table` shows what each read")
        if table:
            text = salestatus.table_text(salestatus.table(db))
            print(escape(text))
            if send:
                from thrift_agent import quiet
                if quiet.state(db=db, s=s) in ("quiet", "signin"):
                    raise typer.BadParameter("not sent: the quiet hours (nothing goes to Telegram then)")
                notify.say(text)
        return
    if probe == sweep:
        raise typer.BadParameter("--probe or --sweep")
    if probe:
        for mp, r in asyncio.run(orders.probe(s, sites)).items():
            print(f"{mp}: {escape(orders.probe_line(r))}")
        return
    for r in asyncio.run(orders.sweep_now(s, _db(), sites)):
        print(escape(orders.sweep_line(r)))


@app.command()
def relist(item_id: str, marketplace: str = typer.Option(None, "--marketplace", help="poshmark | depop | vinted")) -> None:
    """Undo our take-down of an item where the site allows it (Poshmark: For Sale again). The owner's command — never
    automatic."""
    from thrift_agent.post import takedown
    s = settings()
    if not s.is_prod:
        raise typer.BadParameter("relisting runs on the Mac only (machine_role: prod)")
    for line in asyncio.run(takedown.relist(s, _db(), item_id, marketplace)):
        print(escape(line))


@app.command()
def twins(apply: bool = typer.Option(False, "--apply", help="retire / skip as the rule says (else: only list)")) -> None:
    """WO39: priced items flagged "looks like item X" — the same garment shared twice. Lists each pair and what the rule
    does (X not live anywhere: X retired; X live on a site: this item skipped there); --apply does it (once per item,
    one private line each) and brings the done line on the newest group card up to date."""
    from thrift_agent import crosslist
    s, db = settings(), _db()
    found = 0
    for it in db.conn.execute("SELECT * FROM items WHERE owner_price IS NOT NULL AND status NOT IN ('dropped') "
                              "ORDER BY created_at").fetchall():
        tid = pipeline.twin_of(it)
        tw = db.item(tid) if tid else None
        if tw is None or tw["status"] == "dropped":
            continue
        if db.conn.execute("SELECT 1 FROM events WHERE ref=? AND kind='twin_settled'", (it["id"],)).fetchone():
            continue
        found += 1
        live = [r["marketplace"] for r in db.listings_for(tid) if r["status"] in ("posted", "posting")
                or pipeline.unconfirmed_publish(r)]
        plan = f"skip {it['id']} on {', '.join(live)}" if live else f"retire {tid}"
        done = pipeline.settle_twin(s, db, it["id"]) if apply else None
        print(escape(f"{it['id']} ({it['status']}) looks like {tid} ({tw['status']}): {done or plan}"))
    if not found:
        print("no priced item with an unsettled twin")
    if apply:
        crosslist._carry_done(s, db, None)
        print(escape(f"💤 line now: {daily.done_text(s, db)}"))


@app.command()
def cards(backfill: bool = typer.Option(False, "--backfill", help="send the ✅ card of every item live on a site that "
                                        "has none yet, oldest first"),
          dry_run: bool = typer.Option(False, "--dry-run", help="with --backfill: only print the cards")) -> None:
    """WO54 (live 2026-11-09: 19 items live on Depop and Vinted got no ✅ card — the card waited for a paused
    Poshmark): `--backfill` sends the missing cards now, oldest first, at Telegram's pace, each as the poster sends it
    (its links, a "⏳" line for each site still to come); a card already out is never sent again — the running
    poster's sweep sends due cards too, and the two never both send one. `--dry-run` prints them."""
    from thrift_agent import crosslist, quiet
    if not backfill:
        raise typer.BadParameter("say --backfill (with --dry-run to only print the cards)")
    s, db = settings(), _db()
    if not dry_run and quiet.closing(None, db):        # WO54 §3: the Mac sends nothing in the owner's quiet hours
        raise typer.BadParameter(f"the quiet hours ({quiet.cfg().label()}): nothing is sent until they end — run it "
                                 "then (--dry-run works now)")
    done = crosslist.backfill_cards(s, db, dry=dry_run)
    for iid, text in done:
        print(escape(f"— {iid}:\n{text}"))
    verb = "would send" if dry_run else "went through"
    print(f"{len(done)} card{'s' if len(done) != 1 else ''} {verb}" if done else "no item live on a site lacks its card")


@app.command("posh-look")
def posh_look_cmd() -> None:
    """WO74 §8 6: while Poshmark restricts the account the running poster looks at her closet once a day; this asks for
    ONE look now (at its next Poshmark turn, outside the quiet hours) — her word that it is lifted."""
    from thrift_agent import poshpace
    db = _db()
    if not poshpace.restricted(db):
        print("Poshmark isn't recorded as restricted — nothing to look for")
        return
    db.kv_set(poshpace.LOOK_NOW, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    print("asked: the running poster reads her closet once at its next Poshmark turn — a lift is said privately")


@app.command("posh-restore")
def posh_restore_cmd(apply: bool = typer.Option(False, "--apply", help="write: the listings for sale again back to "
                                                "posted (without it nothing changes)"),
                     say: bool = typer.Option(False, "--say", help="send the one private line"),
                     since: str = typer.Option(None, "--since", help="rows delisted from this instant (ISO); default: "
                                               "the restriction's start, Mon Dec 7 2026 7:31 PM New York"),
                     limit: int = typer.Option(None, "--limit", help="read at most this many listings"),
                     pace: float = typer.Option(None, "--pace", help="seconds between two listing reads")) -> None:
    """WO74 §9 — ONLY after Poshmark lifted the restriction (the owner's word): the Poshmark rows the restriction made
    the agent record `delisted` (hidden, not gone) read again on Poshmark's public pages, one at a time — her closet
    first: still restricted → nothing more is read. For sale and not sold → `posted` again; for sale but its item
    sold elsewhere → listed to come off Poshmark FIRST (never restored); 404 → really gone. Nothing on Poshmark is
    clicked."""
    from thrift_agent import poshpace, poshread, poshrestore, quiet
    from thrift_agent.post.base import open_browser
    s, db = settings(), _db()
    if quiet.closing(None, db):
        raise typer.BadParameter(f"the quiet hours ({quiet.cfg().label()}): Poshmark's browser opens on her screen — "
                                 "run it after they end")
    user = s.get("marketplaces.poshmark.username")
    if not user:
        raise typer.BadParameter("marketplaces.poshmark.username isn't set")

    async def read() -> poshrestore.Plan:
        # WO74 §8 4: Poshmark only through its own Chrome profile — this process's (the poster stopped: gui_once.sh)
        try:
            pw, ctx = await open_browser(s.path("chrome_profile"), s["schedule"]["timezone"])
        except Exception as e:  # noqa: BLE001
            raise typer.BadParameter(f"Poshmark's browser didn't open ({type(e).__name__}) — stop the poster first and "
                                     "run it as `bash deploy/gui_once.sh posh-restore`") from None
        try:
            async with poshread.session(ctx, db):
                return await asyncio.to_thread(lambda: poshrestore.plan(
                    DB(s.path("db")), user, since=since or poshrestore.RESTRICTED_AT, limit=limit,
                    pace=poshrestore.PACE if pace is None else pace))
        finally:
            await ctx.close()
            await pw.stop()
    p = asyncio.run(read())
    print(f"her closet: {p.account} — {p.why}")
    for head, rows in (("for sale again → posted", p.restore), ("TAKE OFF POSHMARK FIRST (sold elsewhere)",
                                                                p.first_down),
                       ("really gone (404)", p.gone), ("left as they are", p.left), ("unread", p.unknown)):
        print(f"\n{head}: {len(rows)}")
        for row in rows:
            print(escape("  " + "  ".join(str(x) for x in row if x)))
    if apply:
        print(f"\nrestored: {poshrestore.apply(db, p)}")
        if p.account == "ok":
            poshpace.note_restored(db)               # `thrift resume poshmark` waits for it (WO74 §8 6)
    if say:
        notify.say(poshrestore.line(p))


@app.command("everysite")
def everysite_cmd(ask: bool = typer.Option(False, "--ask", help="have the running poster read the Depop, Vinted and "
                                           "eBay shops again (within 5 minutes; read only) — then run this again"),
                  apply: bool = typer.Option(False, "--apply", help="put what is missing back in line and edit the "
                                             "✅ cards in place (an item that never had a card gets its one)"),
                  say: bool = typer.Option(False, "--say", help="send the one private line"),
                  reuse: bool = typer.Option(False, "--reuse", help="Poshmark's pages as this command last read them "
                                             "(no new reads)")) -> None:
    """The every-site check (2026-11-27): for every active item that isn't sold, the sites it should be on against
    where it is really live — by each site's OWN data: Poshmark's public page of each listing (read here, one GET
    each), Depop's / Vinted's / eBay's own shop lists as the running poster last read them (`--ask` first for fresh
    ones). Prints the table; `--apply` acts on it; `--say` sends "All N items: Poshmark N · Depop N · Vinted N · eBay
    N live; M cards updated; K still waiting (why)" privately. Nothing on a site is clicked."""
    from thrift_agent import crosslist, everysite, quiet
    s, db = settings(), _db()
    if ask:
        everysite.ask(db)
        print("asked the running poster to read the Depop, Vinted and eBay shops at its next photo check (within 5 "
              "minutes; read only) — run `thrift everysite` again after their photocheck_bulk events")
        return
    if (apply or say) and quiet.closing(None, db):     # WO54 §3: the Mac sends nothing in the owner's quiet hours
        raise typer.BadParameter(f"the quiet hours ({quiet.cfg().label()}): nothing is sent or queued until they end "
                                 "(without --apply / --say it only reads)")
    shops = {mp: everysite.load_shop(s, mp) for mp in everysite.SHOP_SITES}
    for mp, shop in shops.items():
        when = shop["at"].astimezone().strftime("%a %I:%M %p") if shop.get("at") else "never"
        print(f"{crosslist.LABEL[mp]}'s own list: read {when}, {shop.get('n', 0)} listings, "
              f"{'to its end' if shop.get('complete') else 'NOT to its end'}"
              + ("" if shop.get("fresh") else f" — [yellow]{escape(shop.get('why') or 'not fresh')}[/]")
              + (f" · {n} live there that no record of ours holds (hers / older: left alone)"
                 if (n := everysite.strangers(db, mp, shop)) else ""))
    items = everysite.active_items(db)
    kept = everysite.shops_dir(s) / "poshmark.json"
    posh = None
    if reuse:
        try:
            posh = json.loads(kept.read_text(encoding="utf-8")).get("readings")
        except (OSError, ValueError):
            posh = None
    if posh is None:
        print(f"reading Poshmark's public page of {len(items)} items (one GET each, paced) …")
        posh = everysite.read_poshmark(db, items)
        try:
            kept.parent.mkdir(parents=True, exist_ok=True)
            kept.write_text(json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                        "readings": posh}), encoding="utf-8")
        except OSError:
            pass
    table = everysite.check(s, db, shops, posh, items)
    print(f"\n{table['n']} active items that aren't sold — live by each site's own data: "
          + " · ".join(f"{crosslist.LABEL[mp]} {table['live'][mp]}" for mp in everysite.SITES))
    for head, rows in (("should be up and isn't", table["waiting"]),
                       ("our records say live, the site's own data doesn't show it", table["doubt"]),
                       ("left as they are", table["left"])):
        print(f"\n{head}: {len(rows)}")
        for iid, mp, why in rows:
            print(escape(f"  {iid}  {crosslist.LABEL[mp]:8s} {table['items'][iid]['title'][:44]:44s} {why}"))
    state = everysite.cards(s, db, table)
    print(f"\n✅ cards: {len(state['stale'])} whose text would change, {len(state['none'])} items that never had one, "
          f"{len(state['dead'])} links to a listing its site doesn't show live")
    for iid, mp, url, how in state["dead"]:
        print(escape(f"  {iid}  {crosslist.LABEL.get(mp, mp):8s} {url}  ({how})"))
    done = None
    if apply:
        done = everysite.apply(s, db, table)
        print(f"\nback in line: {len(done['requeued'])} · left (reached the site, or not requeueable): "
              f"{len(done['kept'])} · cards edited: {len(done['edited'])} · first cards sent: {len(done['sent'])}")
        for iid, mp, why in done["kept"]:
            print(escape(f"  kept {iid} {mp}: {why}"))
    try:
        (everysite.shops_dir(s) / "everysite.json").write_text(json.dumps(
            {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "table": table, "cards": state,
             "done": done}, default=str), encoding="utf-8")
    except OSError:
        pass
    text = everysite.line(table, done)
    print("\n" + escape(text))
    if say:
        from thrift_agent import notify
        notify.ops(text)


@app.command("relist-cycle")
def relist_cycle_cmd(plan: bool = typer.Option(False, "--plan", help="the roll-out as it stands: who is due, the first "
                                               "day's items with their prices, how many days it takes"),
                     send: bool = typer.Option(False, "--send", help="with --plan: also to the owner's private chat"),
                     status: bool = typer.Option(False, "--status", help="the practice runs recorded, the cycles under "
                                                 "way and each site's state"),
                     practice: str = typer.Option(None, "--practice", help="poshmark | depop | vinted | ebay: have the "
                                                  "running poster open that site's delete dialog once, record its "
                                                  "buttons and press Cancel"),
                     item: str = typer.Option(None, "--item", help="with --practice: on this item's listing"),
                     check_reader: str = typer.Option(None, "--check-reader", help="poshmark | depop | vinted | "
                                                      "ebay: have the running poster read the buyers' interest of up "
                                                      "to 3 live listings there, READ ONLY — read in full on every "
                                                      "one, the reader is recorded (the gate's part)"),
                     record: str = typer.Option(None, "--record", help="poshmark | depop | vinted: have the running "
                                                "poster READ one page of that site (--url) and keep its scrubbed "
                                                "shape beside the DB — nothing is clicked"),
                     keep_lower: str = typer.Option(None, "--keep-lower", help="an item id: every site where "
                                                    "she lowered its price by hand keeps HER price at the relist (the "
                                                    "twin of her 'keep her lower price …')"),
                     resume: bool = typer.Option(False, "--resume", help="the brake released: a cycle that paused "
                                                 "itself (an item off a site 2 h after its delete, or 2 relists "
                                                 "failed in a day) goes on — the twin of 'resume relists'"),
                     url: str = typer.Option(None, "--url", help="with --record: the page's address"),
                     candidate: list[str] = typer.Option(None, "--candidate", help="with --record (Depop / Vinted): "
                                                         "a JSON address of the site to read once with GET")) -> None:
    """WO71: the 30-day relist (thrift_agent/relistcycle.py) — an item unsold 30 days after it was live everywhere is
    deleted on every site and posted again as a new listing at her own price. `--plan` prints the roll-out (`--send`:
    to the private chat); `--practice <site>` asks the running poster for that site's practice run (the first real
    delete on a site waits for it); `--status` shows where things stand. The switch itself is `relist_cycle.enabled` /
    `.start` in config/settings.yaml. Nothing here deletes anything."""
    from thrift_agent import crosslist, quiet, relistcycle
    s, db = settings(), _db()
    if resume:
        was = relistcycle.resume(db, "cli")
        print(escape("the 30-day relist goes on" + (f" — it had paused itself: {was.get('why')}" if was else
                                                    " (it wasn't paused; the day's failures count from now)")))
        return
    if keep_lower:
        try:
            kept = relistcycle.keep_item(db, keep_lower.strip())
        except ValueError as e:
            raise typer.BadParameter(str(e)) from None
        print(escape(f"{keep_lower}: " + (f"her lower price is kept at the relist on "
                                           f"{', '.join(crosslist.LABEL[mp] for mp in kept)}" if kept else
                                           "no price of hers below its own on any site — nothing kept")))
        return
    if check_reader:
        site = check_reader.strip().lower()
        if site not in relistcycle.ORDER:
            raise typer.BadParameter("--check-reader poshmark | depop | vinted | ebay")
        relistcycle.request_reader_check(db, site)
        print(f"asked the running poster to read {crosslist.LABEL[site]}'s buyers' interest on up to "
              f"{relistcycle.CHECK_ON} live listings on its next idle turn (read only) — one private line says how "
              "it went")
        return
    if record:
        site = record.strip().lower()
        if site not in relistcycle.HOSTS or not url:
            raise typer.BadParameter("--record poshmark | depop | vinted --url <the page's address>")
        try:
            asked = relistcycle.request_record(db, site, url, list(candidate or []))
        except ValueError as e:
            raise typer.BadParameter(str(e)) from None
        print(escape(f"asked the running poster to read {asked} on its next idle turn (read only: nothing clicked, no "
                     f"name kept) — the result: {s.path('db').parent / 'relist_probe'}/{site}-<time>.json"))
        return
    if practice:
        site = practice.strip().lower()
        if site not in relistcycle.ORDER:
            raise typer.BadParameter("--practice poshmark | depop | vinted | ebay")
        if item and db.item(item) is None:
            raise typer.BadParameter(f"unknown item {item}")
        relistcycle.request_practice(db, site, item)
        print(f"asked the running poster for {crosslist.LABEL[site]}'s practice run on its next idle turn (its delete "
              "dialog opened, its buttons recorded, Cancel pressed — one private line says how it went)")
        return
    if status:
        st = relistcycle.status(db)
        print(f"switched on: {relistcycle.on(s)} (relist_cycle.enabled {s.get('relist_cycle.enabled', False)}, start "
              f"{s.get('relist_cycle.start')}, {relistcycle.per_day(s)} items a day)")
        brake = st["brake"]
        print(escape(f"brake: PAUSED since {brake.get('paused_at')}: {brake.get('why')}" if brake.get("paused_at") else
                     f"brake: not paused (last resumed {brake.get('resumed_at') or 'never'}) · failed today: "
                     f"{len(relistcycle.failed_today(s, db))} · off over the limit: "
                     f"{len(relistcycle.off_too_long(s, db))}"))
        for mp in relistcycle.ORDER:
            rec = st["practice"].get(mp) or {}
            why = relistcycle.ready(s, db, mp)
            print(escape(f"  {crosslist.LABEL[mp]:8s} " + ("ready" if why is None else f"NOT ready: {why}")
                         + (f" · practice {rec.get('at', '')[:16]} buttons {(rec.get('window') or {}).get('buttons')}"
                            if rec else "")))
        states: dict = {}
        for r in st["sites"]:
            states[(r["marketplace"], r["state"])] = states.get((r["marketplace"], r["state"]), 0) + 1
        print(f"cycles under way: {sum(1 for c in st['cycles'] if c['state'] == 'running')} · done: "
              f"{sum(1 for c in st['cycles'] if c['state'] == 'done')}")
        for (mp, state), n in sorted(states.items()):
            print(f"  {crosslist.LABEL.get(mp, mp):8s} {state:9s} {n}")
        for r in st["sites"][:40]:
            if r["state"] in ("skipped", "failed", "left"):
                print(escape(f"    {r['item_id']} {r['marketplace']:8s} {r['state']:8s} {str(r['why'] or '')[:110]}"))
        return
    if not plan:
        raise typer.BadParameter("--plan [--send] | --status | --practice <site> | --record <site> --url <address> "
                                 "| --keep-lower <item> | --resume")
    data = relistcycle.rollout(s, db)
    text = relistcycle.rollout_text(data)
    print(escape(text))
    print(f"\n({data['due']} due · {data['days']} days at {data['per_day']} a day · switched on: {data['on']} · "
          f"start {data['start']})")
    for i in data["items"]:
        print(escape(f"  {i['item']} {i['days_over']:3d} d over  ${i['approved']:<4d} " + " · ".join(
            f"{mp} {'hers' if v.get('hers') else 'stays' if v.get('stays') else '$' + str(v['shown'])}"
            + ("" if v.get("hers") or v.get("stays") else "↑hand" if v.get("hand_raise") else "↓hand"
               if v.get("hand_cut") else "↓kept" if v.get("kept_lower") else "")
            for mp, v in i["sites"].items()) + f"  {i['title'][:40]}"))
    if send:
        if quiet.closing(None, db):
            raise typer.BadParameter(f"the quiet hours ({quiet.cfg().label()}): nothing is sent until they end")
        from thrift_agent import notify
        notify.ops(text)
        print("sent to the private chat")


@app.command("sync")
def sync_cmd(push: bool = typer.Option(True, "--push/--no-push", help="send the changes now"),
             all_: bool = typer.Option(False, "--all", help="every item and listing again, not only the changed ones")
             ) -> None:
    """The items and listings changed since the last sync, and the kept calls, to thrift-api now."""
    from thrift_agent import sales
    db = _db()
    client = _api_or_exit()
    if all_:
        print(f"marked {db.seed_api_dirty(again=True)} items and listings to send again")
    try:
        n, m = sales.push(db, client), sales.flush(db, client)
    except sales.ApiError as e:
        print(f"[red]the API didn't answer[/]: {escape(str(e))} (nothing lost: it goes next time)")
        raise typer.Exit(1) from None
    print(f"synced {n} change{'s' if n != 1 else ''}, {m} kept call{'s' if m != 1 else ''}")


@api_app.command("ping")
def api_ping() -> None:
    """thrift-api's health and mode."""
    from thrift_agent import sales
    client = _api_or_exit()
    try:
        print(escape(json.dumps(client.get("/health"), indent=1)))
    except sales.ApiError as e:
        print(f"[red]not reachable[/]: {escape(str(e))}")
        raise typer.Exit(1) from None


catalogs_app = typer.Typer(help="The marketplaces' listing-form catalogs (data/*_catalog.json, WO30)")
app.add_typer(catalogs_app, name="catalogs")


@catalogs_app.command("check")
def catalogs_check() -> None:
    """Load and validate the Depop and Vinted catalogs (the startup check)."""
    from thrift_agent import catalogs as cats
    problems = cats.check()
    for mp, why in problems.items():
        if why:
            print(f"[red]{mp}[/]: {escape(why)}")
        else:
            c = cats.load(mp)
            print(f"[green]{mp}[/]: {len(c.categories)} categories")
    if any(problems.values()):
        raise typer.Exit(1)


@catalogs_app.command("refresh")
def catalogs_refresh(depop: bool = typer.Option(False, "--depop"), vinted: bool = typer.Option(False, "--vinted"),
                     ) -> None:
    """Re-read the catalogs from the Mac's logged-in Chrome (read-only APIs) and rewrite data/*_catalog.json in the
    same format; the diff goes to the ops chat. The running poster does it between listings."""
    from thrift_agent import crosslist as cl
    from thrift_agent.catalogs import refresh as cat_refresh
    s, db = settings(), _db()
    mps = [m for m, on in (("depop", depop), ("vinted", vinted)) if on] or ["depop", "vinted"]
    if ext := [m for m in mps if cl.driver(s, m) != "playwright"]:
        print(f"[yellow]not refreshed[/] {', '.join(ext)}: on the extension driver (WO32) the poster profile never "
              "visits the site — the saved catalogs stay")
        mps = [m for m in mps if m not in ext]
        if not mps:
            return
    if daily.poster_now(db).running:
        cat_refresh.request(db, mps)
        print(f"[green]asked[/] the running poster to refresh {', '.join(mps)}: the diff goes to the ops chat")
        return
    if not s.is_prod:
        raise typer.BadParameter("the dev machine never opens the marketplaces: run it on the Mac")
    for line in asyncio.run(cat_refresh.run_standalone(s, db, mps)):
        print(escape(line))


@app.command()
def harvest(max_orders: int = 0) -> None:
    """Pull sales + listing pages from the logged-in poster profile into paths.harvest (private/harvest)."""
    from thrift_agent.harvest import harvest as run_harvest
    print(asyncio.run(run_harvest(settings(), max_orders or None)))


@app.command("build-style")
def build_style(keep: int = 30) -> None:
    """Turn harvested listings into few-shot style examples for the copywriter."""
    from thrift_agent.harvest import build_style as run_build
    print(run_build(settings(), keep))


@app.command("eval")
def eval_(fixtures: Path = Path("eval/fixtures")) -> None:
    """Score segmentation + extraction against eval/fixtures/*/expected.yaml."""
    from thrift_agent.eval import run_all, summarize
    print(summarize(run_all(settings(), fixtures)))     # one failing case no longer discards the paid results


if __name__ == "__main__":
    app()


@app.command("import")
def import_cmd(inventory: bool = typer.Option(False, "--inventory", help="READ her closet to its end (Poshmark's own "
                                              "paging, plain HTTP), record every available listing of hers no record "
                                              "of ours holds, download its photos, make its item (the worker writes "
                                              "its listing), compare it with her own listings on Vinted, Depop, eBay"),
               dups: bool = typer.Option(False, "--dups", help="compare the imports with her own listings elsewhere "
                                         "again (after a fresh bulk read of the shops)"),
               plan: bool = typer.Option(False, "--plan", help="the plan: counts, duplicates, eBay's month, the pace, "
                                         "the first day's batch with prices, five examples of her text and mine"),
               send: bool = typer.Option(False, "--send", help="with --plan: to the owner's private chat"),
               status: bool = typer.Option(False, "--status", help="every import and where it stands"),
               go: bool = typer.Option(False, "--go", help="the twin of “go”: the imports start (after the relist "
                                       "speed-up)"),
               skip: str = typer.Option(None, "--skip", help="the twin of “skip <words>”: those items never imported"),
               keep_text: str = typer.Option(None, "--keep-text", help="the twin of “keep her text [<words>]” ('all': "
                                             "every item)"),
               ask_doubts: bool = typer.Option(False, "--ask-doubts", help="ONE private message asking her about the "
                                               "doubtful duplicates (each stays off that site until she answers)"),
               listed: str = typer.Option(None, "--listed", help="the twin of “listed <words>”: her own listing there "
                                          "is that item — nothing posted twice"),
               not_listed: str = typer.Option(None, "--not-listed", help="the twin of “not listed <words>”: it goes "
                                              "up on that site too"),
               fix: str = typer.Option(None, "--fix", help="words naming ONE import not let in yet, to correct with "
                                       "--brand and/or --replace"),
               brand: str = typer.Option(None, "--brand", help="with --fix: the item's brand (from its label); her "
                                         "Poshmark listing's brand field too, at its let-in"),
               replace: str = typer.Option(None, "--replace", help="with --fix: 'old=>new' in every site's title and "
                                           "description (the title kept so)"),
               release: bool = typer.Option(False, "--release", help="open imports.hold_for_release: the corrections "
                                            "are in, the imports may go")) -> None:
    """WO73: her own Poshmark listings (made by hand before the agent) go up on Depop, Vinted and eBay and are the
    agent's from then on (thrift_agent/imports.py). Nothing here posts: the running poster lets the items in, a day's
    share at a time, after “go” and after the relist speed-up."""
    from thrift_agent import crosslist, imports, quiet
    s, db = settings(), _db()
    if (inventory or dups or send) and quiet.is_quiet(None, db):
        print("[yellow]refused: the quiet hours (8:30 AM – 2:00 PM) — nothing runs on the Mac then[/]")
        raise typer.Exit(1)
    if inventory:
        got = imports.inventory(s, db)
        print(got)
        if not got.get("read"):
            raise typer.Exit(1)
        made = imports.make_items(s, db)
        print(f"{len(made)} items made (their photos downloaded) — the worker writes their listings")
    if inventory or dups:
        ebay_hers = None
        if "ebay" in crosslist.enabled(s):
            try:
                from thrift_agent import brands
                from thrift_agent.ebay.poster import EbayPoster
                poster = EbayPoster(s, brands.for_settings(s))

                async def go_ebay():
                    listings, _complete = await poster.client.active()
                    return [{"url": x.url, "title": x.title, "text": x.title, "cover": (x.photos or [None])[0],
                             "price": x.price, "description": x.description} for x in listings if not poster.ours(x)]
                ebay_hers = asyncio.run(go_ebay())
            except Exception as e:  # noqa: BLE001 — eBay unreadable: compared without it, said
                print(f"[yellow]eBay not read: {type(e).__name__}: {e}[/]")
        elsewhere = imports.her_listings_elsewhere(s, db, ebay_hers)
        print({site: len(x) for site, x in elsewhere.items()}, "of her own listings elsewhere;",
              {site: sum(1 for y in x if y.get("cover")) for site, x in elsewhere.items()}, "with a cover")
        found = imports.find_duplicates(s, db, elsewhere)
        for lid, f in found.items():
            print(lid, {site: (d["verdict"], d["dist"], d["score"], d["url"]) for site, d in f.items()})
    if go:
        print(imports.answer(s, db, "go", "", by="cli"))
    if skip:
        print(imports.answer(s, db, "skip", skip, by="cli"))
    if keep_text:
        print(imports.answer(s, db, "keep", "" if keep_text.lower() == "all" else keep_text, by="cli"))
    if listed:
        print(escape(imports.answer(s, db, "listed", listed, by="cli")))
    if not_listed:
        print(escape(imports.answer(s, db, "not_listed", not_listed, by="cli")))
    if fix:
        if not (brand or replace):
            raise typer.BadParameter("--fix <words> needs --brand and/or --replace 'old=>new'")
        print(escape(imports.fix(s, db, fix, brand=brand, replace=replace)))
    if release:
        db.kv_set(imports.RELEASE_KEY, json.dumps({"at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                                   "by": "cli"}))
        db.log(None, "import_released", {"by": "cli"})
        print("released:", imports.started(s, db) or "the imports go now")
    if ask_doubts:
        if quiet.is_quiet(None, db):
            print("[yellow]refused: the quiet hours[/]")
            raise typer.Exit(1)
        print(escape(imports.ask_doubts(s, db) or "no doubtful duplicate open"))
    if plan:
        msgs = imports.send_plan(s, db) if send else imports.plan_messages(s, db)
        for m in msgs:
            print(m, "\n")
    if status or not (inventory or dups or plan or go or skip or keep_text or listed or not_listed or fix
                      or ask_doubts or release):
        for line in imports.status_lines(db):
            print(escape(line))
        print(imports.counts(db), "·", imports.started(s, db) or "running")
