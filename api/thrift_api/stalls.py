"""WO70 §3: a silent stall must be impossible.

Live 2026-11-26: the owner shared 9 items and nothing went up for hours, for four causes nobody was told about — the
Mac's poster stopped 3 h 20 min after a failed deploy, memory pressure held every new listing, the price cards waited
behind an unanswered photo sheet, and the Thrift Chrome's extension was missing. thrift-api runs while the Mac is down,
so it is the watchdog. Each rule here is ONE line to the owner's private (ops) chat per incident, saying what holds it
(a `settings` key per incident, as the other nets keep theirs); every rule rests while the Mac is quiet on purpose or
starting back (quiet.settling) and counts only its working time (quiet.aged); nights 22:00–07:00 send silently
(telegram.send). What the Mac's heartbeat doesn't say — an older Mac without `services`, `deploy`, `battery`,
`memory` or `ext`, or a heartbeat too old to describe it now — is unknown, never an alarm.

- `shares_uncarded`   a share uploaded 20 minutes ago with no price card yet:
                      "📦 Photos shared at 2:41 PM haven't become price cards yet — stage: waiting for her reply to the
                      photo sheet ([Wrong photos]); the Mac is running."
- `priced_unposted`   a price set 30 minutes ago, the item live on no site:
                      "⏳ Zara Moto Jacket priced at 2:50 PM isn't posted yet — waiting on: Poshmark: waiting in line —
                      the Mac is low on memory since 3:43 PM; Depop: waiting in line — the Thrift Chrome's extension is
                      missing."
- `deploy_failed`     the heartbeat's deploy ended rc != 0: "⚠️ Today's update didn't go in — the previous version is
                      running again." (+ " — but the poster isn't running")
- `sites_blocked`     a site paused 2 hours: "⛔ Depop has been blocked since 4:04 PM (logged out) — holding 3 items
                      waiting to post."
- `battery_low`       on battery under 20%: "🔌 Plug in her Mac — 18% battery"
- the agent not running is timers.mac_watch's (one rule for one outage), with `poster_down_since` and `why_down` here:
                      "🛑 The agent isn't running on the Mac since 12:14 PM (today's update failed). …"
- `today_line`        the 9 PM line's "Today: 14 shared · 14 priced · 13 posted on Poshmark, 13 eBay, 9 Depop,
                      0 Vinted (signed out) · 1 waiting".
- `orders_unread`     WO72 (live: Vinted's sold orders unread from Nov 22, said once on Nov 23, never again): a site
                      whose sold orders weren't read for 12 h of working time (the later of the Mac's `ok_at` and the
                      `orders:<site>` heartbeat), or whose last 2+ reads failed (the Mac's `fails`) → ONE private line
                      per site per New York day while it lasts, unless the Mac said its own today (`warned_on`; it
                      gets an hour of its working time to): "⚠️ Vinted's sold orders haven't been read since Sun Nov
                      22, 2:00 PM — each open sale is read from its own page meanwhile (last 3:10 PM)." / "… — and no
                      sale of it was read any other way today." / "… — it has no open sale meanwhile." eBay's (Azure's
                      own read, ebay.read_orders) the same, 12 hours, at once: "… — each open sale is read by its own
                      order meanwhile (last 3:10 PM)."

The heartbeat's new parts (the Mac's beat_info), each optional:
    "services": {"worker": true, "poster": {"running": true, "beat": "<iso>"}},
    "deploy": {"commit": "355c87f", "rc": 0, "at": "<iso>", "rolled_back_to": null},
    "battery": {"percent": 44, "ac": false},
    "memory": {"level": 2, "waiting": ["poshmark", "ebay"], "since": "<iso>"},     (level 1 normal, 2 warning, 4 critical)
    "ext": {"link": "missing", "installed": false}                                 (installed null: unknown)
    "orders_reads": {"vinted": {"ok_at": "<iso>" | null, "failed_at": "<iso>" | null, "fails": 3,   (WO72; per site:
                     "since": "<iso>" | null, "warned_on": "2026-11-29" | null, "sale_reads_at": "<iso>" | null}}
                                                                                   a site it doesn't name: unknown)"""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from . import core, deadlines, ebay, orders, quiet, util, watch
from .db import Database
from .util import iso, parse_time, site_name

SHARE_NO_CARD = timedelta(minutes=20)      # a share this long (working time) after its photos came, with no card yet
SHARE_WINDOW = timedelta(days=1)           # … uploaded within this (history is never replayed)
SHARE_SAID = "share_uncarded_said:"        # settings: + share id — the 📦 line said (once)
# a share whose end is by design no price card: the outcome says so, and the Mac (or the group) told it already
NO_CARD_BY_DESIGN = ("carded", "repeat", "empty", "same_share", "joined", "held", "replaced")
FAILED_BY_DESIGN = ("repeat share", "vanished")    # a failed share the Mac said itself (photomem, vanished_share)
STATE_WORDS = {"work": "being processed", "her": "waiting for her answer", "send": "a card waiting to go out",
               "orphan": "an item with no card"}

PRICED_NOT_POSTED = timedelta(minutes=30)  # priced this long ago (working time) and live on no site
PRICED_WINDOW = timedelta(days=3)          # … priced within this
PRICED_SAID = "priced_unposted_said:"      # settings: + item — the ⏳ line said (once)
LIVE = ("posted", "sold", "delisted")      # a listing that is (or was) live: the item went up there
ROW_WORDS = {"queued": "waiting in line", "posting": "being posted now", "dryrun": "a dry run only (not published)",
             "drafted": "saved as a draft", "failed": "failed", "skipped": "skipped"}
EXTENSION_SITES = ("depop", "vinted")      # the sites the Thrift Chrome's extension lists on

DEPLOY_SAID = "deploy_failed_said:"        # settings: + the deploy's `at` — the ⚠️ line said (once per deploy)
DEPLOY_FRESH = timedelta(hours=24)         # a failed deploy older than this is never said (a new API, an old beat)
DEPLOY_NEAR = timedelta(hours=1)           # a failed deploy this close before an outage is its why

BLOCKED_AFTER = timedelta(hours=2)         # a site paused this long (working time)
BLOCKED_SAID = "site_blocked_said:"        # settings: + "<site>|<since>" — the ⛔ line said (once per pause)

BATTERY_LOW = 20                           # percent, on battery
BATTERY_SAID = "battery_low_said"          # settings: the 🔌 line said this discharge (dropped when on power again)

POSTER_DOWN = timedelta(minutes=10)        # the poster not running this long, by the Mac's own heartbeat
POSTER_OFF_SEEN = "poster_off_seen"        # settings: the first heartbeat that said "not running" (no beat time given)

UNREAD_AFTER = timedelta(hours=12)         # WO72: a site's sold orders not read this long (the Mac's: working time)
UNREAD_FAILS = 2                           # … or this many of its reads in a row failed (the Mac's word)
UNREAD_GIVE = timedelta(hours=1)           # … the Mac says its own daily line: it gets this long (working time) first
UNREAD_SAID = "orders_unread_said:"        # settings: + site — the New York day its line was said
UNREAD_SEEN = "orders_unread_seen:"        # settings: + site — {"day", "at"}: when today's unread was first seen
MAC_SITES = ("poshmark", "depop", "vinted")    # the sites whose sold orders the Mac reads (eBay's: read here)

OFFLINE_TAIL = "Is it plugged in, with the lid open? Her photos are safe in the cloud and will go up when it's back."
FLAT_TAIL = "Plug it in and open the lid — her photos are safe in the cloud and will go up when it's back."
POSTER_TAIL = "Nothing is posted until it runs again."
DEPLOY_TAIL = "The previous version is back, but nothing is posted until the poster runs again."
DEPLOY_SILENT_TAIL = "Her photos are safe in the cloud and will go up when it's back."

SUMMARY_ORDER = ("poshmark", "ebay", "depop", "vinted")
SHORT_PAUSE = {"login": "signed out", "captcha": "CAPTCHA", "verify": "asks for a check", "challenge": "asks for a check",
               "block": "turned away"}
NOT_SHARED = ("repeat", "empty", "same_share")     # the 9 PM count of shares leaves these out


# --- the heartbeat's parts ------------------------------------------------------------------------------------------

def beat(db: Database) -> tuple[datetime | None, dict]:
    """The Mac's last heartbeat: (when, its info) — (None, {}) when it never beat."""
    row = db.one("SELECT last_seen FROM heartbeats WHERE source = 'mac'")
    if row is None:
        return None, {}
    return parse_time(row["last_seen"]), watch._beat_info(db)


def fresh(seen: datetime | None, now: datetime) -> bool:
    """The heartbeat is recent enough to describe the Mac now (watch.MAC_ONLINE, as the other nets judge it)."""
    return seen is not None and timedelta(0) <= now - seen <= watch.MAC_ONLINE


def _part(info: dict, key: str) -> dict:
    value = info.get(key) if isinstance(info, dict) else None
    return value if isinstance(value, dict) else {}


def poster_running(info: dict) -> bool | None:
    """`services.poster.running`: True, False, or None when the heartbeat doesn't say."""
    p = _part(info, "services").get("poster")
    if isinstance(p, bool):
        return p
    if isinstance(p, dict) and isinstance(p.get("running"), bool):
        return p["running"]
    return None


def poster_beat(info: dict) -> datetime | None:
    p = _part(info, "services").get("poster")
    return parse_time(p.get("beat")) if isinstance(p, dict) else None


def deploy_failure(info: dict) -> dict | None:
    """The heartbeat's last deploy when it failed (rc non-zero) and says when: {"rc", "at", "commit", …}; else None."""
    d = _part(info, "deploy")
    rc = d.get("rc")
    if isinstance(rc, str) and re.fullmatch(r"-?\d+", rc.strip()):
        rc = int(rc)
    if isinstance(rc, bool) or not isinstance(rc, int) or rc == 0:
        return None
    at = parse_time(d.get("at"))
    return {**d, "rc": rc, "at": at} if at else None


def battery(info: dict) -> tuple[int | None, bool | None]:
    """(percent, on power) — None for what the heartbeat doesn't say."""
    b = _part(info, "battery")
    pct, ac = b.get("percent"), b.get("ac")
    number = not isinstance(pct, bool) and isinstance(pct, (int, float)) and math.isfinite(pct)
    return (round(pct) if number else None), (ac if isinstance(ac, bool) else None)


def memory_waiting(info: dict) -> tuple[list[str], datetime | None]:
    """The sites whose new listings wait for memory, and since when."""
    m = _part(info, "memory")
    sites = m.get("waiting")
    sites = [str(s).strip().lower() for s in sites if isinstance(s, str)] if isinstance(sites, list) else []
    return sites, parse_time(m.get("since"))


def extension_missing(info: dict) -> bool:
    """`ext.installed` is false — the Thrift Chrome's extension is gone (null or missing: unknown, never said)."""
    return _part(info, "ext").get("installed") is False


def _clock(moment: datetime | None, now: datetime) -> str:
    from .timers import clock
    return clock(moment, now)


def _said(db: Database, key: str) -> bool:
    return core.setting(db, key) is not None


# --- the agent not running (timers.mac_watch's) ---------------------------------------------------------------------

def poster_down_since(db: Database, info: dict, seen: datetime | None, q: quiet.Quiet) -> datetime | None:
    """When the poster stopped, once the Mac's own heartbeat proves it has been down POSTER_DOWN of working time: the
    heartbeat at `seen` says `running: false` and the poster's last beat (else the first heartbeat that said so, kept
    in POSTER_OFF_SEEN) is that long before it. Judged at the heartbeat, never at `now`: a poster restarted since the
    last beat (a deploy's stop and start) is never called down from an old picture. None: running, unknown, or not
    proven yet. Call inside a transaction (it keeps POSTER_OFF_SEEN)."""
    if poster_running(info) is not False or seen is None:
        if core.setting(db, POSTER_OFF_SEEN):
            core.drop_setting(db, POSTER_OFF_SEEN)
        return None
    since = poster_beat(info)
    if since is None:
        first = parse_time(core.setting(db, POSTER_OFF_SEEN))
        if first is None:
            core.put_setting(db, POSTER_OFF_SEEN, iso(seen))
            first = seen
        since = first
    if since <= seen and quiet.active_seconds(since, seen, q) >= POSTER_DOWN.total_seconds():
        return since
    return None


def why_down(info: dict, since: datetime, now: datetime, q: quiet.Quiet, silent: bool) -> tuple[str, str]:
    """The 🛑 line's why and what to do, from the last heartbeat: a failed deploy just before (or after) the outage
    began → "today's update failed"; the poster alone down → "its poster stopped"; silent on battery under 20% → "on
    battery, maybe ran flat"; silent through the quiet hours → "it didn't come back after its quiet hours, which ended
    at 2:00 PM"; else "asleep or off"."""
    d = deploy_failure(info)
    if d is not None and since - DEPLOY_NEAR <= d["at"] <= now + timedelta(minutes=5):
        word = "today's" if deadlines.local(d["at"]).date() == deadlines.local(now).date() else "its last"
        return f"{word} update failed", DEPLOY_SILENT_TAIL if silent else DEPLOY_TAIL
    if not silent:
        return "its poster stopped", POSTER_TAIL
    pct, ac = battery(info)
    if ac is False and pct is not None and pct < BATTERY_LOW:
        return "on battery, maybe ran flat", FLAT_TAIL
    ended = quiet.ended_between(since, now, q)
    if ended is not None:
        return f"it didn't come back after its quiet hours, which ended at {_clock(ended, now)}", OFFLINE_TAIL
    return "asleep or off", OFFLINE_TAIL


def mac_words(seen: datetime | None, info: dict, now: datetime, q: quiet.Quiet) -> str:
    """"running" | "running, its poster stopped" | "not answering since 12:14 PM" — the Mac as its last heartbeat
    and its silence say."""
    from .timers import mac_silent
    if seen is None:
        return "not answering"
    if mac_silent(seen, now, q):
        return f"not answering since {_clock(seen, now)}"
    if poster_running(info) is False:
        return "running, its poster stopped"
    return "running"


# --- 📦 a share with no price card ----------------------------------------------------------------------------------

_SHARE_ID = re.compile(r"(\d{4})-(\d{2})-(\d{2})_(\d{2})(\d{2})(\d{2})")


def _shared_at(share_id: str) -> datetime | None:
    """The moment in the share's id (the Shortcut's local date and time: 2026-11-26_144100_…), else None."""
    m = _SHARE_ID.match(share_id)
    if not m:
        return None
    try:
        local = datetime(*(int(x) for x in m.groups()), tzinfo=ZoneInfo(deadlines.TZ))
    except ValueError:
        return None
    return local.astimezone(util.UTC)


def _first_time(*values) -> datetime | None:
    for v in values:
        t = parse_time(v)
        if t is not None:
            return t
    return None


def _stage(led: dict | None, up: dict | None) -> str | None:
    """The share's stage in words — from the Mac's ledger (its `state` / `waiting`, else its last step), else Azure's
    own ledger; None when the share is no one's to chase (taken by the Mac, its ledger row not synced yet: unknown)."""
    if led is None:
        if up is not None and not up.get("fetched_at"):
            return "still in Azure — the Mac hasn't taken it"
        return None
    if (led.get("outcome") or "").lower() == "failed":
        return f"it failed — {(led.get('reason') or 'no reason recorded').strip()[:160]}"
    state = (led.get("state") or "").strip().lower()
    waiting = (led.get("waiting") or "").strip().rstrip(".")
    if state and waiting:
        return f"waiting for {waiting}"
    if state:
        return STATE_WORDS.get(state, state)
    step, _ = watch._step_of(led)
    if step == "grouped":
        return "grouped into items, no card sent yet"
    if step == "complete":
        return "all its photos in, not grouped yet"
    got, of = int(led.get("received") or 0), int(led.get("expected") or 0)
    return f"its photos still arriving ({got} of {of})" if of else "its photos still arriving"


def shares_uncarded(db: Database, now: datetime | None = None, mode: str | None = None,
                    q: quiet.Quiet | None = None) -> list[str]:
    """A share uploaded (Azure's `shares_in`: its last photo; or the Mac's ledger: complete, else received) more than
    SHARE_NO_CARD of the Mac's working time ago, with no price card yet (`carded_at` empty) and no end that is by design
    no card (repeat, empty, same_share, joined, held, replaced; a failure the Mac said itself) → ONE private line:
    "📦 Photos shared at 2:41 PM haven't become price cards yet — stage: <the ledger's words>; the Mac is <running /
    running, its poster stopped / not answering since …>." Whether or not the Mac is online — the line says it. A
    share the older nets told already (watch.shares_watch's / uploads_watch's ⏳) is not told twice. Test shares never.
    Returns the share ids said."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return []
    q = q or quiet.read(db)
    if quiet.settling(now, q):
        return []
    floor = now - SHARE_WINDOW
    ups = {r["share_id"]: r for r in db.query(
        "SELECT share_id, count, received, started_at, ended_at, last_received_at, fetched_at, test FROM shares_in "
        "WHERE received > 0 AND COALESCE(last_received_at, ended_at, started_at) >= ?", (iso(floor),))}
    ledger = {r["id"]: r for r in db.query(
        "SELECT * FROM shares WHERE carded_at IS NULL AND (outcome IS NULL OR outcome = 'failed') "
        "AND COALESCE(complete_at, received_at, updated_at) >= ?", (iso(floor),))}
    missing = [sid for sid in ups if sid not in ledger]
    for start in range(0, len(missing), 200):
        part = missing[start:start + 200]
        ledger.update({r["id"]: r for r in db.query(
            f"SELECT * FROM shares WHERE id IN ({', '.join('?' * len(part))})", tuple(part))})
    seen, info = beat(db)
    out = core.Outbox(now, mode)
    said = []
    with db.tx():
        for sid in sorted(set(ups) | set(ledger)):
            led, up = ledger.get(sid), ups.get(sid)
            if (led and led.get("test")) or (up and up.get("test")):
                continue
            if led and led.get("carded_at"):
                continue
            outcome = (led.get("outcome") or "").strip().lower() if led else ""
            if outcome in NO_CARD_BY_DESIGN:
                continue
            if outcome == "failed" and any(k in (led.get("reason") or "").lower() for k in FAILED_BY_DESIGN):
                continue
            if led and (led.get("state") or "").strip().lower() == "done":
                continue                                  # every item had its card or needs none: the outcome follows
            at = _first_time(*((up["last_received_at"], up["ended_at"], up["started_at"]) if up else ()),
                             *((led.get("complete_at"), led.get("received_at")) if led else ()))
            if at is None or at < floor or not quiet.aged(at, now, SHARE_NO_CARD, q):
                continue
            if any(_said(db, key + sid) for key in (SHARE_SAID, watch.STUCK_SAID, watch.UNFETCHED_SAID)):
                continue                                  # said once (or told by the older nets: never twice)
            stage = _stage(led, up)
            if stage is None:
                continue
            when = _clock(_shared_at(sid) or at, now)
            out.ops(f"📦 Photos shared at {when} haven't become price cards yet — stage: {stage}; the Mac is "
                    f"{mac_words(seen, info, now, q)}.")
            core.put_setting(db, SHARE_SAID + sid, iso(now))
            said.append(sid)
    out.flush()
    return said


# --- ⏳ a price set, live nowhere -----------------------------------------------------------------------------------

def _row_reason(row: dict | None) -> str:
    row = row or {}
    status = (row.get("status") or "").strip().lower()
    error = (row.get("error") or "").strip()
    if error:
        return error[:140]
    if not status:
        return "not queued yet"
    return ROW_WORDS.get(status, status)


def _site_reason(mp: str, row: dict | None, info: dict, now: datetime) -> str:
    """One site's reason: its row's (its error, else its state), and what the Mac's heartbeat says holds that site —
    its pause, the memory wait, the extension missing."""
    extras = []
    p = _part(_part(info, "sites"), mp)
    if p:
        extras.append(f"{watch.pause_words(p)} since {_clock(parse_time(p.get('since')), now)}")
    waiting, since = memory_waiting(info)
    if mp in waiting:
        extras.append("the Mac is low on memory" + (f" since {_clock(since, now)}" if since else ""))
    if mp in EXTENSION_SITES and extension_missing(info):
        extras.append("the Thrift Chrome's extension is missing")
    return _row_reason(row) + (" — " + ", ".join(extras) if extras else "")


def priced_unposted(db: Database, now: datetime | None = None, mode: str | None = None,
                    q: quiet.Quiet | None = None) -> list[str]:
    """An item priced (`items.priced_at`) more than PRICED_NOT_POSTED of the Mac's working time ago and live on NO
    site (no listing posted — or sold / taken down since) → ONE private line naming each site's reason: "⏳ <title>
    priced at 2:50 PM isn't posted yet — waiting on: Poshmark: waiting in line — the Mac is low on memory since
    3:43 PM; Depop: …." The reasons come from each site's row and, while the heartbeat is fresh, the Mac's paused
    sites, its memory wait and a missing extension; a silent Mac is named as such. eBay is one of the sites while it
    is on, for the items it is owed (as watch.not_live). Test items never. Returns the items said."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return []
    q = q or quiet.read(db)
    if quiet.settling(now, q):
        return []
    seen, info = beat(db)
    now_info = info if fresh(seen, now) else {}
    ebay_since = ebay.on_since(db, now)
    out = core.Outbox(now, mode)
    said = []
    with db.tx():
        rows = db.query("SELECT id, title, priced_at FROM items WHERE COALESCE(priced, 0) = 1 AND COALESCE(test, 0) = 0 "
                        "AND COALESCE(status, '') NOT IN ('dropped', 'sold', 'canary') AND priced_at IS NOT NULL "
                        "AND priced_at <= ? AND priced_at >= ? ORDER BY priced_at, id",
                        (iso(now - PRICED_NOT_POSTED), iso(now - PRICED_WINDOW)))
        for it in rows:
            priced = parse_time(it["priced_at"])
            if priced is None or not quiet.aged(priced, now, PRICED_NOT_POSTED, q):
                continue
            if _said(db, PRICED_SAID + it["id"]):
                continue
            listings = {r["marketplace"]: r for r in db.query(
                "SELECT marketplace, status, error FROM listings WHERE item_id = ?", (it["id"],))}
            if any((r.get("status") or "") in LIVE or watch.relisting(r) for r in listings.values()):
                continue                                  # up somewhere (watch.not_live chases the rest at 2 h) — or
                #                                           WO71: it was, and its listing is being posted again
            sites = list(util.CORE_SITES)
            if ebay_since is not None and (util.EBAY in listings or priced >= ebay_since):
                sites.append(util.EBAY)
            parts = [f"{site_name(mp)}: {_site_reason(mp, listings.get(mp), now_info, now)}" for mp in sites]
            if (words := mac_words(seen, info, now, q)) != "running":
                parts.append(f"the Mac: {words}")        # not answering, or its poster stopped
            out.ops(f"⏳ {it['title'] or 'An item'} priced at {_clock(priced, now)} isn't posted yet — waiting on: "
                    + "; ".join(parts) + ".")
            core.put_setting(db, PRICED_SAID + it["id"], iso(now))
            said.append(it["id"])
    out.flush()
    return said


# --- ⚠️ a failed deploy ---------------------------------------------------------------------------------------------

def deploy_failed(db: Database, now: datetime | None = None, mode: str | None = None,
                  q: quiet.Quiet | None = None) -> list[str]:
    """The heartbeat's `deploy` ended with rc != 0 (a new `at`, within DEPLOY_FRESH) → ONE private line per deploy:
    "⚠️ Today's update didn't go in — the previous version is running again." — " — but the poster isn't running"
    added while the (fresh) heartbeat says so. Returns the deploys' `at` said."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return []
    q = q or quiet.read(db)
    if quiet.settling(now, q):
        return []
    seen, info = beat(db)
    d = deploy_failure(info)
    if d is None or not timedelta(minutes=-5) <= now - d["at"] <= DEPLOY_FRESH:
        return []
    key = DEPLOY_SAID + iso(d["at"])
    if _said(db, key):
        return []
    day = deadlines.local(d["at"]).date()
    today = deadlines.local(now).date()
    word = "Today's" if day == today else "Yesterday's" if day == today - timedelta(days=1) else "The last"
    text = f"⚠️ {word} update didn't go in — the previous version is running again"
    if fresh(seen, now) and poster_running(info) is False:
        text += " — but the poster isn't running"
    out = core.Outbox(now, mode)
    with db.tx():
        core.put_setting(db, key, iso(now))
        out.ops(text + ".")
    out.flush()
    return [iso(d["at"])]


# --- ⛔ a site blocked for hours ------------------------------------------------------------------------------------

def _holding(db: Database, site: str) -> str:
    """"holding 3 items waiting to post and 1 take-down" — what the paused site keeps from going up or coming down
    (eBay's take-downs are Azure's: never held by the Mac's pause)."""
    row = db.one("SELECT COUNT(DISTINCT l.item_id) AS n FROM listings l JOIN items i ON i.id = l.item_id WHERE "
                 "l.marketplace = ? AND l.status IN ('queued', 'posting') AND COALESCE(i.test, 0) = 0 AND "
                 "COALESCE(i.status, '') NOT IN ('dropped', 'sold', 'canary')", (site,))
    items = int(row["n"]) if row else 0
    downs = 0
    if site != util.EBAY:
        row = db.one("SELECT COUNT(*) AS n FROM delist_tasks WHERE marketplace = ? AND status IN ('pending', 'running') "
                     "AND COALESCE(kind, 'delist') <> 'repost'", (site,))
        downs = int(row["n"]) if row else 0
    parts = ([f"{items} item{'s' if items != 1 else ''} waiting to post"] if items else []) + (
        [f"{downs} take-down{'s' if downs != 1 else ''}"] if downs else [])
    return "holding " + " and ".join(parts) if parts else "nothing waiting on it yet"


def sites_blocked(db: Database, now: datetime | None = None, mode: str | None = None,
                  q: quiet.Quiet | None = None) -> list[str]:
    """A site the (fresh) heartbeat shows paused since more than BLOCKED_AFTER of working time — any kind: a sign-in,
    a CAPTCHA, a check page, failures, the owner's own pause → ONE private line per site per pause: "⛔ Depop has been
    blocked since 4:04 PM (logged out) — holding 3 items waiting to post." Returns "<site>|<since>" said."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return []
    q = q or quiet.read(db)
    if quiet.settling(now, q):
        return []
    seen, info = beat(db)
    if not fresh(seen, now):
        return []                                         # an old picture: the 🛑 line's, never a guess
    out = core.Outbox(now, mode)
    said = []
    with db.tx():
        for site, p in sorted(_part(info, "sites").items(), key=lambda kv: util.SITE_ORDER.get(kv[0], 9)):
            if not isinstance(p, dict) or site not in util.SITES:
                continue
            since = parse_time(p.get("since"))
            if since is None or not quiet.aged(since, now, BLOCKED_AFTER, q):
                continue
            key = f"{site}|{iso(since)}"
            if _said(db, BLOCKED_SAID + key):
                continue
            out.ops(f"⛔ {site_name(site)} has been blocked since {_clock(since, now)} ({watch.pause_words(p)}) — "
                    f"{_holding(db, site)}.")
            core.put_setting(db, BLOCKED_SAID + key, iso(now))
            said.append(key)
    out.flush()
    return said


# --- 🔌 the battery -------------------------------------------------------------------------------------------------

def battery_low(db: Database, now: datetime | None = None, mode: str | None = None,
                q: quiet.Quiet | None = None) -> str:
    """On battery under BATTERY_LOW% (the fresh heartbeat) → ONE private "🔌 Plug in her Mac — 18% battery" per
    discharge (said again only after a heartbeat on power). "said" | "said_before" | "ok" | "unknown" | "quiet"."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return "ok"
    seen, info = beat(db)
    pct, ac = battery(info)
    if ac is True:
        if _said(db, BATTERY_SAID):
            core.drop_setting(db, BATTERY_SAID)       # on power again: the next discharge is a new episode
        return "ok"
    q = q or quiet.read(db)
    if quiet.settling(now, q):
        return "quiet"
    if not fresh(seen, now) or ac is None or pct is None:
        return "unknown"
    if pct >= BATTERY_LOW:
        return "ok"
    if _said(db, BATTERY_SAID):
        return "said_before"
    out = core.Outbox(now, mode)
    with db.tx():
        core.put_setting(db, BATTERY_SAID, iso(now))
        out.ops(f"🔌 Plug in her Mac — {pct}% battery")
    out.flush()
    return "said"


# --- ⚠️ a site's sold orders not read (WO72) ---------------------------------------------------------------------

def _day_time(moment: datetime, now: datetime) -> str:
    """"3:10 PM" today, else "Sun Nov 22, 2:00 PM" — the owner's zone."""
    local = deadlines.local(moment)
    hm = f"{local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"
    return hm if local.date() == deadlines.local(now).date() else f"{deadlines.fmt_day(local.date())}, {hm}"


def _open_on(db: Database, site: str) -> int:
    """The site's sales still to be settled (GET /sales?state=unsettled's)."""
    row = db.one(f"SELECT COUNT(*) AS n FROM sales s WHERE s.marketplace = ? AND {core.SALE_LISTS['unsettled']}",
                 (site,))
    return int(row["n"]) if row else 0


def unread_line(site: str, last_ok: datetime | None, since: datetime | None, single: datetime | None, open_sales: int,
                now: datetime) -> str:
    """"⚠️ Vinted's sold orders haven't been read since Sun Nov 22, 2:00 PM — each open sale is read from its own page
    meanwhile (last 3:10 PM)." — `single`: the last read of a sale one by one today; without one "— and no sale of it
    was read any other way today." (or "— it has no open sale meanwhile."); never a read it can't name ("couldn't be
    read since <the first failure>")."""
    name = site_name(site)
    if last_ok is not None:
        head = f"⚠️ {name}'s sold orders haven't been read since {_day_time(last_ok, now)}"
    elif since is not None:
        head = f"⚠️ {name}'s sold orders couldn't be read since {_day_time(since, now)}"
    else:
        head = f"⚠️ {name}'s sold orders couldn't be read"
    own = "by its own order" if site == util.EBAY else "from its own page"
    if single is not None:
        return f"{head} — each open sale is read {own} meanwhile (last {_day_time(single, now)})."
    if open_sales:
        return f"{head} — and no sale of it was read any other way today."
    return f"{head} — it has no open sale meanwhile."


def _gave_the_mac(db: Database, site: str, today: str, now: datetime, q: quiet.Quiet) -> bool:
    """The Mac says its own daily line (its `warned_on`): it gets UNREAD_GIVE of its working time from the day's first
    sighting (kept in UNREAD_SEEN) before thrift-api says it instead."""
    seen = core._loads(core.setting(db, UNREAD_SEEN + site)) or {}
    first = parse_time(seen.get("at")) if seen.get("day") == today else None
    if first is None:
        core.put_setting(db, UNREAD_SEEN + site, json.dumps({"day": today, "at": iso(now)}, sort_keys=True))
        return False
    return quiet.aged(first, now, UNREAD_GIVE, q)


def _ebay_unread(db: Database, now: datetime, today: str, day_start: datetime, singly: dict) -> str | None:
    """eBay's own orders read (ebay.read_orders: its last whole read, ebay.ORDERS_READ; its failure, ORDERS_ERROR) not
    working for UNREAD_AFTER — while eBay is on and connected (a refused permission has its own 🔐 line)."""
    if not ebay.configured() or ebay._consent(db) is None or not ebay.on(db) or ebay._get(db, ebay.NEEDS):
        return None
    if core.setting(db, UNREAD_SAID + util.EBAY) == today:
        return None
    ok = parse_time(core.setting(db, ebay.ORDERS_READ))
    began = parse_time((ebay._get(db, ebay.ORDERS_ERROR) or {}).get("since"))
    if (ok is not None and now - ok < UNREAD_AFTER) or (ok is None and (began is None or now - began < UNREAD_AFTER)):
        return None
    single = singly.get(util.EBAY)
    return unread_line(util.EBAY, ok, began, single if single is not None and day_start <= single <= now else None,
                       _open_on(db, util.EBAY), now)


def orders_unread(db: Database, now: datetime | None = None, mode: str | None = None,
                  q: quiet.Quiet | None = None) -> list[str]:
    """WO72: a site whose sold orders haven't been read — the Mac's: UNREAD_AFTER of its working time since the later
    of its own last good read (`orders_reads.<site>.ok_at`) and the last one that reached here (`orders:<site>`), or
    its last UNREAD_FAILS+ reads failed (`fails`); eBay's (read here): UNREAD_AFTER — → ONE private line per site per
    New York day while it lasts (`unread_line`), not on a day the Mac said its own (`warned_on`), and only once the Mac
    had UNREAD_GIVE to (`_gave_the_mac`). The Mac's part of the heartbeat must be there and fresh: a site it doesn't
    name is unknown, never an alarm, and a silent Mac is mac_watch's. Rests while the Mac is quiet or starting back.
    Returns the sites said."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return []
    q = q or quiet.read(db)
    if quiet.settling(now, q):
        return []
    local = deadlines.local(now)
    today = local.date().isoformat()
    day_start = datetime.combine(local.date(), time(0), tzinfo=ZoneInfo(deadlines.TZ))
    seen, info = beat(db)
    reads = _part(info, "orders_reads") if fresh(seen, now) else {}
    swept = {site: parse_time(at) for site, at in orders.swept(db).items()}
    singly = orders.sale_reads(db)
    out = core.Outbox(now, mode)
    said = []
    with db.tx():
        for site in MAC_SITES:
            entry = reads.get(site)
            if not isinstance(entry, dict):
                continue                                  # the heartbeat doesn't say: unknown, never an alarm
            ok = max((t for t in (parse_time(entry.get("ok_at")), swept.get(site)) if t is not None), default=None)
            fails = entry.get("fails")
            failing = isinstance(fails, int) and not isinstance(fails, bool) and fails >= UNREAD_FAILS
            if not (failing or (ok is not None and quiet.aged(ok, now, UNREAD_AFTER, q))):
                if core.setting(db, UNREAD_SEEN + site) is not None:
                    core.drop_setting(db, UNREAD_SEEN + site)       # read again: the next time is a new first sighting
                continue
            if str(entry.get("warned_on") or "") == today or core.setting(db, UNREAD_SAID + site) == today:
                continue                                  # said today — by the Mac, or here
            if not _gave_the_mac(db, site, today, now, q):
                continue
            single = max((t for t in (parse_time(entry.get("sale_reads_at")), singly.get(site))
                          if t is not None and day_start <= t <= now), default=None)
            since = parse_time(entry.get("since")) or parse_time(entry.get("failed_at"))
            out.ops(unread_line(site, ok, since, single, _open_on(db, site), now))
            core.put_setting(db, UNREAD_SAID + site, today)
            said.append(site)
        if (line := _ebay_unread(db, now, today, day_start, singly)) is not None:
            out.ops(line)
            core.put_setting(db, UNREAD_SAID + util.EBAY, today)
            said.append(util.EBAY)
    out.flush()
    return said


def run(db: Database, now: datetime | None = None, mode: str | None = None, q: quiet.Quiet | None = None) -> dict:
    """Every rule here, in the 5-minute timer (the agent not running: timers.mac_watch, beside it)."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return {}
    q = q or quiet.read(db)
    return {"shares": shares_uncarded(db, now, mode, q), "priced": priced_unposted(db, now, mode, q),
            "deploy": deploy_failed(db, now, mode, q), "blocked": sites_blocked(db, now, mode, q),
            "battery": battery_low(db, now, mode, q), "orders": orders_unread(db, now, mode, q)}


# --- the 9 PM line's day --------------------------------------------------------------------------------------------

def _bounds(day: str) -> tuple[str, str]:
    """The local day's [start, end) in stored (UTC ISO) form."""
    d = datetime.fromisoformat(day).date()
    tz = ZoneInfo(deadlines.TZ)
    lo = datetime.combine(d, time(0), tzinfo=tz)
    hi = datetime.combine(d + timedelta(days=1), time(0), tzinfo=tz)
    return iso(lo), iso(hi)


def _on_day(share_id: str, at: object, day: str) -> bool:
    if _SHARE_ID.match(share_id):
        return share_id.startswith(day)
    t = parse_time(at)
    return t is not None and deadlines.local(t).date().isoformat() == day


def short_pause(p: dict) -> str:
    """A paused site in two words, for the 9 PM count: "signed out", "CAPTCHA", "paused by you", "paused"."""
    if p.get("kind") == "account":
        return SHORT_PAUSE.get(p.get("page") or "", "stopped by a page")
    return "paused by you" if p.get("owner") else "paused"


def today_line(db: Database, day: str, now: datetime | None = None) -> str:
    """WO70 §3, the 9 PM line's count of the day: "Today: 14 shared · 14 priced · 13 posted on Poshmark, 13 eBay,
    9 Depop, 0 Vinted (signed out) · 1 waiting" — her shares (not test, not repeat / empty / same_share; the Mac's
    ledger and Azure's own), the items priced that local day, each site's listings posted that day (a site the
    heartbeat shows paused: its pause in parentheses), and the items priced today that aren't live anywhere yet.
    WO71: a listing posted today in place of an earlier one (a relist: its row held another listing before, its item
    is older than today) is not one of the day's posts — the line above says "· N relisted" (watch.relisted_line)."""
    lo, hi = _bounds(day)
    shares: set[str] = set()
    left_out: set[str] = set()
    for r in db.query("SELECT id, received_at, outcome, test FROM shares WHERE id LIKE ? OR (received_at >= ? AND "
                      "received_at < ?)", (f"{day}%", lo, hi)):
        if r["test"] or (r["outcome"] or "").lower() in NOT_SHARED:
            left_out.add(r["id"])
        elif _on_day(r["id"], r["received_at"], day):
            shares.add(r["id"])
    for r in db.query("SELECT share_id, started_at, test FROM shares_in WHERE share_id LIKE ? OR (started_at >= ? AND "
                      "started_at < ?)", (f"{day}%", lo, hi)):
        if r["test"]:
            left_out.add(r["share_id"])
        elif _on_day(r["share_id"], r["started_at"], day):
            shares.add(r["share_id"])
    shares -= left_out
    priced = {r["id"]: r["status"] for r in db.query(
        "SELECT id, status FROM items WHERE priced_at >= ? AND priced_at < ? AND COALESCE(test, 0) = 0 AND "
        "COALESCE(status, '') NOT IN ('dropped', 'canary')", (lo, hi))}
    posted = {r["marketplace"]: int(r["n"]) for r in db.query(
        "SELECT l.marketplace, COUNT(*) AS n FROM listings l LEFT JOIN items i ON i.id = l.item_id WHERE "
        "l.posted_at >= ? AND l.posted_at < ? AND l.status IN ('posted', 'sold', 'delisted') AND "
        "NOT (COALESCE(l.former, '') <> '' AND COALESCE(i.created_at, '') < ?) AND "
        "COALESCE(i.test, 0) = 0 GROUP BY l.marketplace", (lo, hi, lo))}
    waiting = sum(1 for iid, status in priced.items() if status != "sold" and db.one(
        "SELECT 1 AS n FROM listings WHERE item_id = ? AND status IN ('posted', 'sold', 'delisted') LIMIT 1",
        (iid,)) is None)
    paused = watch._paused_sites(db)
    on = set(ebay.sites(db))
    marks = []
    for mp in (m for m in SUMMARY_ORDER if m in on):
        p = paused.get(mp) if isinstance(paused.get(mp), dict) else None
        mark = f"{posted.get(mp, 0)} " + ("posted on " if not marks else "") + site_name(mp)
        marks.append(mark + (f" ({short_pause(p)})" if p else ""))
    return (f"Today: {len(shares)} shared · {len(priced)} priced · " + ", ".join(marks)
            + f" · {waiting} waiting")
