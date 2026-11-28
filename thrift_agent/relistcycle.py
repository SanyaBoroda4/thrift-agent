"""WO71 — the 30-day cycle's relist (the owner, 2026-11-27: "if the item is not sold for one month I want agent to
delete and relist as a new one using initial price without the discount"): −10% at day 14 (pricedrop.py), and at day
30, still unsold, the item is DELETED on every site and posted again as a NEW listing at her own price; the new
listing starts the next cycle. This module is the day-30 half.

- **When** (`due`): `pricedrop.relist_due` — the price-drop clock (live on every site it is meant to be on) + 30 days.
  Never an item sold or taken down anywhere, a test item, one she excluded ("no relist" → items.no_relist), nor one
  whose cycle is still open.
- **How many** (`plan`): at most `relist_cycle.per_day` (10) ITEMS started a New York day, the longest overdue first;
  nothing before `relist_cycle.start`, nothing while a site's delete path has no practice run (`ready`).
- **The records**: `relist_cycles` (the item's Nth relist) and `relist_sites` — one row per site, which is the OLD
  listing's record: its address, id, posted_at and price; `relisted` once the new listing is live, with the new
  address beside it. The `listings` row stays one per (item, site): it goes `posted` (old address) → `queued` (no
  address, error "relisting: …", only once the old listing is GONE by the site's own data) → `posted` (the new
  address, its own posted_at; its fields name `relisted_from`, `cycle`, `relist_price`). Each row is changed by one
  UPDATE (three site workers, two threads).
- **A site's turn** (`run_one`, its own worker on an idle turn — after take-downs, new listings, edits and price
  drops; never in the quiet hours): the gate (`ready`), ours (`relistsites`: our recorded address / SKU and OUR title
  in the site's own data — anything else is left and reported), not sold and nobody in the middle of it (an open
  offer, reserved, a buyer's conversation in the last 3 days, in a bundle, a Best Offer pending — and unreadable is
  never "none": skipped for today), then the delete (the recorded dialog, pressed once), gone by the site's own
  data, and only then the row back in line: the normal queue posts the new listing.
- **Her own price** (`own_price`): the price she approved (items.owner_price), or a HIGHER price that site shows
  which we never set — never a price the agent dropped; a price SHE lowered there by hand is a discount too (the
  relist goes back up; `hand_cut` names it for the roll-out plan).
- **After** (`follow`): the ✅ card edited with the new link; ONE silent group line a day (`announce`); the cut's stage
  back to 0 — the clock restarts by itself when the last site is live again (pricedrop.clock).

Nothing here presses a control: the sites' own drivers do (post/poshmark.py, post/ext_driver.py, ebay/poster.py)."""
from __future__ import annotations

import json
import math
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from thrift_agent import crosslist, notify
from thrift_agent.config import Settings
from thrift_agent.db import DB, loads

PER_DAY = 10                                 # items started a New York day
LISTING_AGE = timedelta(days=30)             # a site's own listing younger than this stays for this cycle (`stays`;
#                                              pricedrop.RELIST_AFTER — the item's month, here the listing's own)
AGAIN_AFTER = timedelta(days=7)              # an item's next cycle never starts sooner after its last one (`due`)
OFFER_WAIT = timedelta(days=2)               # the owner, 2026-11-27: an open offer is waited for 2 days at most
INTEREST_DAYS = 3                            # a buyer's conversation this recent keeps the listing for today
TRIES = 3                                    # a site's delete failed this often: ONE private line, left to her
RETRY = timedelta(minutes=30)                # a delete not confirmed gone: the listing is looked at again this soon
DUE, SKIPPED, DELETED, RELISTED, FAILED, LEFT = "due", "skipped", "deleted", "relisted", "failed", "left"
OPEN = (DUE, SKIPPED, DELETED)               # a site still to do
MARK = "relisting: "                         # the `error` of a row between its delete and its new listing
PRACTICE = "relist_practice"                 # kv: {site: {"at", "window", "item", "ok"}} — the delete dialog recorded
SAID = "relist_said"                         # kv: the local day the group's line went out
WAITING = "relist_waiting_said"              # kv: the local day "not started: no practice run yet" was said privately
HAND = "listed by hand"                      # handlisted.py's mark on a row she listed herself: never touched
NO_RELIST = re.compile(r"^\s*no[\s-]*re[\s-]*lists?\s*[.!]?\s*$", re.I)
ORDER = ("poshmark", "depop", "vinted", "ebay")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds") if t else None


def _t(value) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _tz(s: Settings | None) -> ZoneInfo:
    return ZoneInfo((s.get("schedule.timezone") if s is not None else None) or "America/New_York")


def local_day(s: Settings | None, t: datetime | None = None) -> str:
    return (t or _now()).astimezone(_tz(s)).date().isoformat()


def per_day(s: Settings | None) -> int:
    try:
        return max(0, int((s.get("relist_cycle.per_day") if s is not None else None) or PER_DAY))
    except (TypeError, ValueError):
        return PER_DAY


def on(s: Settings | None, now: datetime | None = None) -> bool:
    """The cycle is switched on (the repo's settings — never the Mac's local ones) and its start time has come."""
    if s is None or not s.get("relist_cycle.enabled", False):
        return False
    start = _t(s.get("relist_cycle.start"))
    return start is None or (now or _now()) >= start


def cuts_on(s: Settings | None, now: datetime | None = None) -> bool:
    """The day-14 cut (pricedrop.plan) runs: with the cycle's own switch — one roll-out, nothing on any site changes
    before the owner has its plan (at the install the cut would have reached every item 14–29 days old at once: 28 on
    2026-11-27) — or by itself when `price_drop.alone` says so (the relist held back longer than the cut should
    wait). Without settings (a test, the CLI's own plan of one item): on."""
    return s is None or on(s, now) or bool(s.get("price_drop.alone", False))


def title_of(db: DB, iid: str) -> str:
    it = db.item(iid)
    render = ((loads(it["renders"]) or {}).get("poshmark") or {}) if it is not None and it["renders"] else {}
    return str(render.get("title") or iid)


# ---------------------------------------------------------------- her own price

HER_WORD = "owner"                           # price_changes.stage of her own price from Telegram (pricedrop.OWNER)


def _our_changes(db: DB, iid: str, mp: str, since: str | None = None) -> list[tuple[str, float | None, float]]:
    """The price changes the agent itself made on this site that went through, oldest first: (stage, the price the
    site showed right before — read from the site itself —, the price set). Stage `auto_…`: a cut of the agent's;
    `owner`: her own price from Telegram ("price 80"), set on every site. `since`: only those planned after that
    moment — the PRESENT listing's own, once the site has been posted again (the deleted listing's cuts and her
    hand prices on it say nothing about the new one)."""
    rows = db.conn.execute(
        "SELECT stage, old_price, new_price, created_at FROM price_changes WHERE item_id=? AND marketplace=? AND "
        "dry=0 AND status='done' AND new_price IS NOT NULL AND (stage LIKE 'auto_%' OR stage=?) "
        "ORDER BY COALESCE(done_at, updated_at), created_at", (iid, mp, HER_WORD)).fetchall()
    start = _t(since)
    return [(str(r[0] or ""), float(r[1]) if r[1] is not None else None, float(r[2])) for r in rows
            if start is None or ((made := _t(r[3])) is not None and made > start)]


def _last_relist(db: DB, iid: str, mp: str):
    """This site's latest relist that went through: its row (`price`: what the new listing went up at — her own
    price there at that time; for eBay the base), None when the site was never posted again by the cycle."""
    return db.conn.execute("SELECT * FROM relist_sites WHERE item_id=? AND marketplace=? AND state=? ORDER BY cycle "
                           "DESC LIMIT 1", (iid, mp, RELISTED)).fetchone()


def _standing(db: DB, it, mp: str) -> tuple[int, list, bool]:
    """(her price on the site as far as the agent's own records go, the agent's changes on the PRESENT listing,
    whether that listing is one the cycle posted). Her approved price; from the second cycle on, what the site's
    listing went up at last time (a raise of hers that was kept, a lower price she said to keep) — until a newer
    word of hers in Telegram, which is her price everywhere again."""
    approved = int(it["owner_price"] or 0)
    prev = _last_relist(db, it["id"], mp)
    changes = _our_changes(db, it["id"], mp, since=prev["posted_at"] if prev is not None else None)
    if prev is not None and prev["price"] and not any(stage == HER_WORD for stage, _old, _new in changes):
        return int(prev["price"]), changes, True
    return approved, changes, prev is not None


def hand_prices(changes: list[tuple[str, float | None, float]], live: float | None,
                posted: float | None = None) -> list[float]:
    """The prices SHE set by hand on a site, as the site itself showed them, oldest first: the price read before each
    of the agent's cuts when it isn't what the agent had left there, and the price it shows now when it isn't what
    the agent left last. Her own price from Telegram is her newest word everywhere: what she did by hand before it no
    longer counts. `posted`: the price the listing went up at, when it is known not to be hers (eBay's first price is
    the formula's) — without it the first price read is returned too and the caller compares it with her approved
    price (the live records, 2026-11-27: every hand change of hers was made on the site, none by a reply)."""
    out, last = [], posted
    for stage, old, new in changes:
        if stage == HER_WORD:
            out, last = [], new
            continue
        if old is not None and (last is None or abs(old - last) >= 0.5):
            out.append(old)
        last = new
    if live is not None and (last is None or abs(live - last) >= 0.5):
        out.append(live)
    return out


def _live_price(row) -> float | None:
    try:
        live = row["price_live"] if "price_live" in row.keys() else None
        return float(live) if live is not None else None
    except (TypeError, ValueError):
        return None


def own_price(db: DB, it, row, kept: dict | None = None) -> dict:
    """What the item is relisted at on this site: {"price": the site's price — for eBay her BASE, its own price is
    worked out from it as at the first posting —, "shown": the price the buyer will see, "live": what the site shows
    now, "hand_raise": she raised it there by hand (kept), "hand_cut": she lowered it there by hand (undone: named
    in the roll-out plan), "kept_lower": she said "keep her lower price" for it (her lower price stays)}."""
    kept = kept_lower(db) if kept is None else kept
    if row["marketplace"] == "ebay":
        return _own_ebay(db, it, row, kept)
    out = _own_price(db, it, row)
    if out["hand_cut"] and row["marketplace"] in (kept.get(it["id"]) or []) and out.get("hand") is not None:
        price = int(round(out["hand"]))                  # HER lower price — not one the agent dropped after it
        out.update(price=price, shown=price, hand_cut=False, kept_lower=True)
    return out


def _own_price(db: DB, it, row) -> dict:
    standing, changes, ours = _standing(db, it, row["marketplace"])
    live = _live_price(row)
    # a listing the cycle posted went up at `standing`: that first price is no hand price of hers
    hers = hand_prices(changes, live, posted=float(standing) if ours else None)
    out = {"price": standing, "shown": standing, "live": live, "hand_raise": False, "hand_cut": False}
    top = max(hers, default=None)
    if top is not None and top > standing + 0.5:             # the agent never raises: that one was hers — kept
        out.update(price=int(round(top)), shown=int(round(top)), hand_raise=True)
    elif (low := [h for h in hers if h < standing - 0.5]):   # a discount of her own: back up (named in the plan)
        out.update(hand_cut=True, hand=low[-1])              # (`hand`: the last price she set there herself)
    return out


def _own_ebay(db: DB, it, row, kept: dict) -> dict:
    """eBay's price is never typed (WO57): it is worked out from a base for the same profit as Poshmark — so the
    relist's base is her own price ON POSHMARK (her approved price; one she raised there by hand; her lower one when
    she said keep it), her approved price when the item isn't live there. (Live 2026-11-27: the backfill had taken
    each item's Poshmark price of that day as its base — a $75 hand-priced item would have gone back up on eBay at
    the formula of its $35 card price.) A price she set on eBay itself after it went up: higher than the formula's →
    kept (the base that gives at least that); lower → a hand cut, undone unless she says keep it."""
    from thrift_agent.ebay import prices as ebay_prices
    base, changes, _ours = _standing(db, it, "ebay")
    posh = db.listing(it["id"], "poshmark")
    if posh is not None and posh["status"] == "posted" and posh["url"]:
        base = int(own_price(db, it, posh, kept)["price"])
    live = _live_price(row)
    out = {"price": base, "shown": base, "live": live, "hand_raise": False, "hand_cut": False}
    try:
        formula = ebay_prices.for_base(row, base)
    except Exception:  # noqa: BLE001 — no fee table / no category kept: her base, eBay's price worked out at the post
        return out
    out["shown"] = formula
    # the price it went up at was the formula's, never hers: the first price read before a cut of ours, or — with no
    # cut yet — the row's own price
    if changes:
        posted = changes[0][1] if changes[0][0] != HER_WORD else None
    else:
        posted = float(row["price"]) if row["price"] is not None else None
    hers = hand_prices(changes, live, posted=posted)
    top = max(hers, default=None)
    if top is not None and top > formula + 0.5:              # raised on eBay by hand: the base that gives at least that
        raised = base
        while ebay_prices.for_base(row, raised) < top and raised < base * 3 + 50:
            raised += 1
        out.update(price=raised, shown=ebay_prices.for_base(row, raised), hand_raise=True)
    elif (low := [h for h in hers if h < formula - 0.5]):
        out.update(hand_cut=True, hand=low[-1])
        if "ebay" in (kept.get(it["id"]) or []):             # her lower eBay price stays: the highest base not above it
            lower = base
            while lower > 1 and ebay_prices.for_base(row, lower) > low[-1]:
                lower -= 1
            out.update(price=lower, shown=ebay_prices.for_base(row, lower), hand_cut=False, kept_lower=True)
    return out


# ---------------------------------------------------------------- who is due

def excluded(db: DB, it, rows=None) -> str | None:
    """Why the item is never relisted by the cycle (None: it may be) — from our records."""
    if it is None:
        return "no such item"
    if ("test" in it.keys() and it["test"]) or it["status"] in ("canary", "dropped"):
        return "a test item / the canary / a dropped twin"
    if "no_relist" in it.keys() and it["no_relist"]:
        return "the owner said no relist"
    if not it["owner_price"]:
        return "no approved price"
    return None


def stays(row, now: datetime) -> str | None:
    """Why this site's listing is left as it is in this cycle (None: it is deleted and posted again): she listed it
    there by hand — hers, never touched; or it went up less than a cycle ago — the ITEM is a month old, that listing
    isn't (an eBay listing the backfill added weeks after the others: live 2026-11-27 an item due for its relist had
    gone up on eBay that same morning). It goes with the item's next cycle; its price stays what it is."""
    if str(row["error"] or "").startswith(HAND):
        return "hers: listed by hand — never touched"
    posted = _t(row["posted_at"])
    if posted is not None and now - posted < LISTING_AGE:
        days = (now - posted).days
        return f"posted {days} day{'s' if days != 1 else ''} ago — not a month old: it goes with the next cycle"
    return None


def _live_rows(db: DB, iid: str, rows=None) -> list:
    return [r for r in (rows if rows is not None else db.listings_for(iid)) if r["status"] == "posted" and r["url"]]


def open_cycle(db: DB, iid: str):
    return db.conn.execute("SELECT * FROM relist_cycles WHERE item_id=? AND state='running' ORDER BY cycle DESC "
                           "LIMIT 1", (iid,)).fetchone()


def due(s: Settings | None, db: DB, now: datetime | None = None) -> list[tuple[str, datetime]]:
    """(item, when its relist fell due), the longest overdue first — every posted item past day 30 of its clock that
    isn't excluded and has no cycle under way."""
    from thrift_agent import pricedrop
    now = now or _now()
    out = []
    for it in db.conn.execute("SELECT * FROM items WHERE status='posted'").fetchall():
        rows = db.listings_for(it["id"])
        if excluded(db, it, rows) or open_cycle(db, it["id"]) is not None:
            continue
        # a cycle that closed with nothing posted again (a site shows it sold before our records do, a delete that
        # kept failing, a listing that isn't ours) leaves the item's clock where it was: not started again at once
        last = _t(db.conn.execute("SELECT MAX(started_at) FROM relist_cycles WHERE item_id=?", (it["id"],)).fetchone()[0])
        if last is not None and now - last < AGAIN_AFTER:
            continue
        when = pricedrop.relist_due(db, it, rows, now)
        if when is not None and when <= now and any(stays(r, now) is None for r in _live_rows(db, it["id"], rows)):
            out.append((it["id"], when))
    return sorted(out, key=lambda x: (x[1], x[0]))


def started_on(s: Settings | None, db: DB, day: str) -> int:
    """How many items' cycles were started that New York day."""
    return sum(1 for (at,) in db.conn.execute("SELECT started_at FROM relist_cycles WHERE started_at IS NOT NULL")
               if (t := _t(at)) is not None and local_day(s, t) == day)


# ---------------------------------------------------------------- the gate: a practice run on the current form

def practices(db: DB) -> dict:
    data = loads(db.kv_get(PRACTICE)) or {}
    return data if isinstance(data, dict) else {}


def record_practice(db: DB, site: str, record: dict | None) -> None:
    """The site's delete dialog as its practice run recorded it (Cancel pressed, the listing still live) — None takes
    it back (the dialog differed at a real delete: the practice run is asked for again)."""
    with db.tx():
        data = practices(db)
        if record is None:
            data.pop(site, None)
        else:
            data[site] = {**record, "at": _iso(_now())}
        db.kv_set(PRACTICE, json.dumps(data))
    db.log(None, "relist_practice", {"site": site, **({k: record.get(k) for k in ("ok", "window", "item", "why")}
                                                     if record else {"taken_back": True})})


def ready(s: Settings | None, db: DB, site: str) -> str | None:
    """Why this site's listings can't be deleted yet (None: they can): its delete path needs a practice run that
    passed on the current form, and its buyers' interest must be readable (`relistsites`)."""
    from thrift_agent import relistsites
    adapter = relistsites.ADAPTERS.get(site)
    if adapter is None:
        return "no relist known for this site"
    # (a reader not proven on the live site no longer holds a site back — the owner, 2026-11-27: "if there is any
    # doubt, it is always better to delete and relist"; what it can't read is relisted all the same)
    if not adapter.needs_practice:
        return None
    rec = practices(db).get(site)
    if not rec:
        return "no practice run yet (its delete dialog isn't recorded)"
    if not rec.get("ok"):
        return f"its practice run didn't pass ({rec.get('why') or 'see the event'})"
    return None


def not_ready(s: Settings | None, db: DB, sites: list[str] | None = None) -> dict[str, str]:
    sites = sites if sites is not None else [mp for mp in ORDER if s is None or mp == "poshmark" or
                                             mp in crosslist.enabled(s)]
    return {mp: why for mp in sites if (why := ready(s, db, mp)) is not None}


# ---------------------------------------------------------------- the plan: the day's items

def start(s: Settings | None, db: DB, iid: str, when: datetime, now: datetime | None = None) -> int | None:
    """The item's next cycle: one row per site it is live on — `due`, with the old listing's record and her own price
    there; a row that stays (`stays`: she listed it by hand, or it went up less than a cycle ago) is `left`. Returns
    the cycle's number, None when it has one under way or no listing of ours is to be posted again."""
    now = now or _now()
    it = db.item(iid)
    if it is None or open_cycle(db, iid) is not None:
        return None
    rows = _live_rows(db, iid)
    if not any(stays(r, now) is None for r in rows):
        return None
    n = 1 + int(db.conn.execute("SELECT COALESCE(MAX(cycle), 0) FROM relist_cycles WHERE item_id=?",
                                (iid,)).fetchone()[0])
    stamp = _iso(now)
    with db.tx() as c:
        c.execute("INSERT INTO relist_cycles (item_id, cycle, state, due_at, started_at, base_price, updated_at) "
                  "VALUES (?,?,?,?,?,?,?)", (iid, n, "running", _iso(when), stamp, int(it["owner_price"] or 0), stamp))
        for r in rows:
            kept = stays(r, now)
            price = own_price(db, it, r)
            c.execute("INSERT INTO relist_sites (item_id, marketplace, cycle, state, old_url, old_listing_id, "
                      "old_posted_at, old_price, price, why, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (iid, r["marketplace"], n, LEFT if kept else DUE, r["url"], r["listing_id"], r["posted_at"],
                       price["live"] if price["live"] is not None else r["price"], price["price"], kept, stamp))
    db.log(iid, "relist_started", {"cycle": n, "due": _iso(when),
                                   "sites": [r["marketplace"] for r in rows if stays(r, now) is None],
                                   "stay": [r["marketplace"] for r in rows if stays(r, now) is not None]})
    return n


def plan(s: Settings | None, db: DB, now: datetime | None = None) -> list[str]:
    """The housekeeping's call: today's items started — up to `per_day` a New York day, the longest overdue first.
    Nothing while the cycle is off or before its start; nothing while any site's delete path isn't ready (said once
    a day privately: an item is relisted on all its sites, never on half of them for want of a practice run)."""
    now = now or _now()
    if not on(s, now):
        return []
    waiting = due(s, db, now)
    if not waiting:
        return []
    if (missing := not_ready(s, db)):
        # the owner, 2026-11-27: an item goes ahead on the sites that are clear — a site not ready (its practice
        # run not passed on the current form) keeps its listings as they are until it is; said once a day
        sites = [mp for mp in ORDER if s is None or mp == "poshmark" or mp in crosslist.enabled(s)]
        if all(mp in missing for mp in sites):
            return []                                  # no site can delete at all: nothing is started
        day = local_day(s, now)
        if db.kv_get(WAITING) != day:
            db.kv_set(WAITING, day)
            notify.say("♻️ Fresh listings go ahead without " + "; ".join(
                f"{crosslist.LABEL[mp]} ({why})" for mp, why in missing.items()) + " until its delete is practised.")
    room = per_day(s) - started_on(s, db, local_day(s, now))
    out = []
    for iid, when in waiting[:max(0, room)]:
        if start(s, db, iid, when, now) is not None:
            out.append(iid)
    return out


# ---------------------------------------------------------------- one site's turn

def _site_rows(db: DB, site: str, now: datetime) -> list:
    """The site's rows to work on now: `due`, or `skipped` whose day is over — the oldest cycle first."""
    rows = db.conn.execute("SELECT s.* FROM relist_sites s JOIN relist_cycles c ON c.item_id=s.item_id AND "
                           "c.cycle=s.cycle WHERE s.marketplace=? AND s.state IN (?, ?) AND c.state='running' "
                           "ORDER BY c.started_at, s.item_id", (site, DUE, SKIPPED)).fetchall()
    return [r for r in rows if r["state"] == DUE or ((t := _t(r["skip_until"])) is None or t <= now)]


def _set(db: DB, row, **values) -> None:
    values["updated_at"] = _iso(_now())
    cols = ", ".join(f"{k}=?" for k in values)
    db.conn.execute(f"UPDATE relist_sites SET {cols} WHERE item_id=? AND marketplace=? AND cycle=?",
                    (*values.values(), row["item_id"], row["marketplace"], row["cycle"]))


def _tomorrow(s: Settings | None, now: datetime) -> datetime:
    """The next New York day's 2:05 PM (after the quiet hours): when a site skipped today is looked at again."""
    local = now.astimezone(_tz(s))
    nxt = (local + timedelta(days=1)).replace(hour=14, minute=5, second=0, microsecond=0)
    return nxt.astimezone(timezone.utc)


def _skip(s: Settings | None, db: DB, row, why: str, now: datetime, until: datetime | None = None) -> None:
    _set(db, row, state=SKIPPED, why=why[:300], skip_until=_iso(until or _tomorrow(s, now)))
    db.log(row["item_id"], "relist_skipped", {"site": row["marketplace"], "cycle": row["cycle"], "why": why[:300]})


def _leave(db: DB, row, why: str, say: str | None = None) -> None:
    """This site's listing is left as it is for good in this cycle (sold meanwhile, not the listing we recorded…);
    `say`: ONE private line."""
    _set(db, row, state=LEFT, why=why[:300])
    db.log(row["item_id"], "relist_left", {"site": row["marketplace"], "cycle": row["cycle"], "why": why[:300]})
    if say:
        notify.say(say)
    _settle(db, row["item_id"], row["cycle"])


def _stop_item(db: DB, iid: str, cycle: int, why: str) -> None:
    """Sold on a site: an item sold anywhere is never relisted — every site not yet deleted is left."""
    for r in db.conn.execute("SELECT * FROM relist_sites WHERE item_id=? AND cycle=? AND state IN (?, ?)",
                             (iid, cycle, DUE, SKIPPED)).fetchall():
        _set(db, r, state=LEFT, why=why[:300])
    db.log(iid, "relist_stopped", {"cycle": cycle, "why": why[:300]})
    _settle(db, iid, cycle)


def _settle(db: DB, iid: str, cycle: int) -> bool:
    """Every site of the cycle settled (relisted, left or failed): the cycle is done; the cut's stage back to 0 —
    the price-drop clock restarts by itself with the new listings' posted_at. True when it closed now."""
    left = db.conn.execute("SELECT COUNT(*) FROM relist_sites WHERE item_id=? AND cycle=? AND state IN (?, ?, ?)",
                           (iid, cycle, *OPEN)).fetchone()[0]
    if left:
        return False
    cur = db.conn.execute("UPDATE relist_cycles SET state='done', done_at=?, updated_at=? WHERE item_id=? AND "
                          "cycle=? AND state='running'", (_iso(_now()), _iso(_now()), iid, cycle))
    if cur.rowcount != 1:
        return False
    if db.conn.execute("SELECT 1 FROM relist_sites WHERE item_id=? AND cycle=? AND state=?",
                       (iid, cycle, RELISTED)).fetchone():
        db.set_item(iid, drop_stage=0, last_drop_at=None)
    db.log(iid, "relist_done", {"cycle": cycle, "sites": {r["marketplace"]: r["state"] for r in db.conn.execute(
        "SELECT marketplace, state FROM relist_sites WHERE item_id=? AND cycle=?", (iid, cycle))}})
    return True


def price_for(db: DB, iid: str, mp: str) -> int | None:
    """The price a row between its delete and its new listing is posted at (her own price on that site; for eBay the
    base its price is worked out from) — None for any other row (the queue's own rules apply)."""
    r = db.conn.execute("SELECT price FROM relist_sites WHERE item_id=? AND marketplace=? AND state=? ORDER BY cycle "
                        "DESC LIMIT 1", (iid, mp, DELETED)).fetchone()
    return int(r["price"]) if r is not None and r["price"] else None


def _requeue(s: Settings | None, db: DB, row, now: datetime) -> None:
    """The old listing is GONE by its site's own data: the row back in line for the normal queue — no address, the
    mark, her own price; Depop with its next SKU; Poshmark's item `ready` again (its queue takes ready items)."""
    iid, mp, cycle = row["item_id"], row["marketplace"], row["cycle"]
    extra = {}
    if mp == "depop":
        from thrift_agent import relist
        extra["sku"] = relist.next_depop_sku(db, iid)
    listing = db.listing(iid, mp)
    fields = (loads(listing["fields_json"]) or {}) if listing is not None and listing["fields_json"] else {}
    fields.update({"relisted_from": row["old_url"], "cycle": cycle, "relist_price": row["price"]})
    with db.tx():
        db.conn.execute("UPDATE relist_sites SET state=?, deleted_at=?, sku=?, why=NULL, updated_at=? WHERE item_id=? "
                        "AND marketplace=? AND cycle=?", (DELETED, _iso(now), extra.get("sku"), _iso(now), iid, mp, cycle))
        # (the deleted listing's last price and photo reads are never the new listing's: cleared, read again once up)
        db.upsert_listing(iid, mp, status="queued", url=None, listing_id=None, attempts=0, fields_json=fields,
                          price_live=None, price_read_at=None, photos_live=None, photos_read_at=None,
                          error=f"{MARK}cycle {cycle} — the old listing was deleted, the new one is on its way")
        if mp == "poshmark":
            db.set_item(iid, status="ready")
    db.log(iid, "relist_deleted", {"site": mp, "cycle": cycle, "old": row["old_url"], "price": row["price"], **extra})


async def run_one(s: Settings, db: DB, site: str, poster, ctx=None, shots: Path | None = None,
                  now: datetime | None = None) -> bool:
    """The site's next relist step (see the module), by its worker. True when it worked on one."""
    from thrift_agent import relistsites
    from thrift_agent.post.base import AccountBlocked
    now = now or _now()
    if follow(s, db, site):
        return True
    if not on(s, now) or ready(s, db, site) is not None:
        return False
    adapter = relistsites.ADAPTERS[site]
    for row in _site_rows(db, site, now):
        iid = row["item_id"]
        listing = db.listing(iid, site)
        if listing is None or listing["status"] != "posted" or listing["url"] != row["old_url"]:
            _leave(db, row, f"its row is {listing['status'] if listing is not None else 'gone'} now — not the "
                            "listing the cycle started with")
            return True
        if _sold(db, iid):
            _stop_item(db, iid, row["cycle"], "sold meanwhile: a take-down, never a relist")
            return True
        title = title_of(db, iid)
        try:
            seen = await adapter.look(s, db, poster, ctx, listing, title, now)
        except AccountBlocked:
            raise
        except Exception as e:  # noqa: BLE001 — the owner, 2026-11-27: doubt relists — the listing is OURS by our
            # own record of its address; its delete reads the site again and proves it gone before a new one goes up
            seen = {"state": "live", "ours": None, "busy": [], "reserved": [], "interest": [],
                    "unknown": [f"its own data couldn't be read ({type(e).__name__}: {e})"[:300]]}
        site_name = crosslist.LABEL.get(site, site)
        if seen.get("state") == "sold":
            _stop_item(db, iid, row["cycle"], f"{site_name} shows it sold")
            return True
        if seen.get("state") == "gone" and row["deleted_at"]:
            # our own delete, pressed on an earlier turn, took after all (the site's data lagged behind it): the
            # listing is gone by its own data now — never left deleted and not posted again
            db.log(iid, "relist_delete_took", {"site": site, "cycle": row["cycle"], "pressed": row["deleted_at"]})
            _requeue(s, db, row, now)
            return True
        if seen.get("state") == "live" and int(row["tries"] or 0) >= TRIES:
            why = str(row["why"] or "the listing is still there after the delete")[:300]
            _set(db, row, state=FAILED, why=why)             # three presses, still there: left to her — said once
            notify.say(f"⚠️ {title} couldn't be deleted on {site_name} for its fresh listing after {TRIES} tries: "
                       f"{why}. It stays as it is there: {row['old_url']}")
            db.log(iid, "relist_failed", {"site": site, "cycle": row["cycle"], "why": why, "tries": TRIES})
            _settle(db, iid, row["cycle"])
            return True
        if seen.get("state") != "live" and row["deleted_at"]:
            # Delete was pressed there and its page now shows it neither for sale nor gone: nothing the cycle knows
            # — said once, left for a look (never a second press on it, never a new listing beside it)
            why = seen.get("why") or f"{site_name}'s own data doesn't show it for sale"
            _set(db, row, state=FAILED, why=f"after Delete was pressed: {why}"[:300])
            notify.say(f"⚠️ {title}: Delete was pressed on {site_name} for its fresh listing, and its page now says "
                       f"neither gone nor for sale ({why}) — nothing more is done there: {row['old_url']}")
            db.log(iid, "relist_failed", {"site": site, "cycle": row["cycle"], "why": why, "after_press": True})
            _settle(db, iid, row["cycle"])
            return True
        if seen.get("state") != "live":
            _skip(s, db, row, seen.get("why") or f"{site_name}'s own data doesn't show it for sale", now)
            return True
        if seen.get("ours") is False:
            _leave(db, row, seen.get("why") or "not the listing we recorded",
                   say=f"♻️ {title}: {site_name}'s listing at {row['old_url']} isn't the one the agent recorded "
                       f"({seen.get('why') or 'its own data differs'}) — left as it is, not relisted there.")
            return True
        if seen.get("hold"):                              # eBay: this month's free listings used up (a fee, no buyer)
            _skip(s, db, row, "; ".join(seen["hold"]), now, until=seen.get("until"))
            return True
        # the owner's rule (2026-11-27): "if there is any doubt, it is always better to delete and relist" — ONLY a
        # real deal in progress waits: reserved / a pending sale while it is, an open offer 2 days at most; a buyer's
        # bundle, comment or chat and anything unreadable are noted and the listing goes ahead
        if seen.get("reserved"):
            _skip(s, db, row, "a sale in progress: " + "; ".join(seen["reserved"]), now)
            return True
        if seen.get("busy"):
            since = _t(row["offer_since"]) if "offer_since" in row.keys() else None
            if since is None:
                _set(db, row, offer_since=_iso(now))
                since = now
            if now - since < OFFER_WAIT:
                _skip(s, db, row, "an open offer: " + "; ".join(seen["busy"])
                      + f" (waited for until {(since + OFFER_WAIT).astimezone(_tz(s)):%a %b %d})", now)
                return True
            db.log(iid, "relist_offer_waited", {"site": site, "cycle": row["cycle"], "since": _iso(since),
                                                "offers": seen["busy"]})
        if seen.get("unknown") or seen.get("interest"):
            db.log(iid, "relist_despite", {"site": site, "cycle": row["cycle"], "unknown": seen.get("unknown") or [],
                                           "interest": seen.get("interest") or []})
        # right before the delete: a sale that arrived in the last minutes (GET /tasks once more, as before a price's
        # Save) stops it — a sold item is never deleted and posted again
        try:
            from thrift_agent import sales
            sales.fetch_tasks(db, [mp for mp in ORDER if mp == "poshmark" or s is None or mp in crosslist.enabled(s)],
                              force=True)
        except Exception:  # noqa: BLE001 — the API away: our own records decide
            pass
        if _sold(db, iid):
            _stop_item(db, iid, row["cycle"], "sold meanwhile: a take-down, never a relist")
            return True
        record = practices(db).get(site) or {}
        try:
            got = await adapter.delete(s, db, poster, ctx, listing, record, shots)
        except AccountBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            got = {"gone": False, "error": f"{type(e).__name__}: {e}"}
        if got.get("sold"):
            _stop_item(db, iid, row["cycle"], f"{site_name} shows it sold")
            return True
        if got.get("dialog_differs"):                     # the form changed: nothing pressed — a new practice run
            record_practice(db, site, None)
            _skip(s, db, row, f"its delete dialog isn't the one the practice run recorded ({got.get('error')})", now)
            notify.say(f"♻️ {site_name}'s delete dialog changed ({got.get('error')}) — nothing was deleted; its "
                       "practice run is needed again before any relist there.")
            return True
        if not got.get("gone"):
            # the button may have been pressed and the site's data not shown it yet: `deleted_at` remembers the
            # attempt, the next look decides — gone → posted again (above); still there → pressed again, three
            # times in all, then left to her (above)
            tries = int(row["tries"] or 0) + 1
            why = str(got.get("error") or "the listing is still there after the delete")[:300]
            _set(db, row, tries=tries, why=why, state=SKIPPED, skip_until=_iso(now + RETRY), deleted_at=_iso(now))
            db.log(iid, "relist_failed", {"site": site, "cycle": row["cycle"], "why": why, "tries": tries})
            return True
        _requeue(s, db, row, now)
        return True
    return False


def _sold(db: DB, iid: str) -> bool:
    """Our own records hold a sale of the item: a listing `sold`, or a take-down that came for it."""
    return bool(any(r["status"] == "sold" for r in db.listings_for(iid)) or
                db.conn.execute("SELECT 1 FROM takedowns WHERE item_id=? LIMIT 1", (iid,)).fetchone())


def follow(s: Settings | None, db: DB, site: str) -> bool:
    """A row deleted earlier: once the queue has its new listing live — the old listing `relisted` with the new
    address, the card edited; a queue that gave up for good → `failed`, ONE private line. True when one settled."""
    worked = False
    for row in db.conn.execute("SELECT * FROM relist_sites WHERE marketplace=? AND state=?", (site, DELETED)).fetchall():
        iid = row["item_id"]
        listing = db.listing(iid, site)
        if listing is None:
            continue
        if listing["status"] == "posted" and listing["url"] and listing["url"] != row["old_url"]:
            _set(db, row, state=RELISTED, new_url=listing["url"], posted_at=listing["posted_at"])
            db.log(iid, "relisted_fresh", {"site": site, "cycle": row["cycle"], "old": row["old_url"],
                                           "new": listing["url"], "price": listing["price"]})
            try:
                if s is not None:
                    crosslist.refresh_card(s, db, iid)
            except Exception as e:  # noqa: BLE001 — the card is cosmetic; the record is what counts
                db.log(iid, "card_edit", {"error": f"{type(e).__name__}: {e}"[:200]})
            _settle(db, iid, row["cycle"])
            worked = True
        elif listing["status"] == "skipped":
            why = f"posting it again ended skipped: {listing['error'] or ''}"[:300]
            _set(db, row, state=FAILED, why=why)
            notify.say(f"⚠️ {title_of(db, iid)} was deleted on {crosslist.LABEL.get(site, site)} for its fresh "
                       f"listing, but the new one didn't go up: {why}")
            db.log(iid, "relist_failed", {"site": site, "cycle": row["cycle"], "why": why})
            _settle(db, iid, row["cycle"])
            worked = True
    return worked


# ---------------------------------------------------------------- the group's daily line, the heartbeat

def relisted_today(s: Settings | None, db: DB, now: datetime | None = None) -> dict[str, list]:
    """{item: its site rows relisted this New York day}."""
    day = local_day(s, now)
    out: dict[str, list] = {}
    for r in db.conn.execute("SELECT * FROM relist_sites WHERE state=? ORDER BY posted_at", (RELISTED,)).fetchall():
        t = _t(r["updated_at"])
        if t is not None and local_day(s, t) == day:
            out.setdefault(r["item_id"], []).append(r)
    return out


def day_line(s: Settings | None, db: DB, now: datetime | None = None) -> str | None:
    """"♻️ Fresh listings today (her prices): Moncler snowsuit — Poshmark $80 · Depop $82 · Vinted $78 · eBay $76; …
    (links on the cards)" — the items relisted today whose sites are settled, with eBay left out for the month said."""
    from thrift_agent import pricedrop
    items = relisted_today(s, db, now)
    parts, no_ebay = [], 0
    for iid, rows in items.items():
        if open_cycle(db, iid) is not None and any(
                r["state"] == DELETED for r in db.conn.execute(
                    "SELECT state FROM relist_sites WHERE item_id=? AND cycle=?", (iid, rows[0]["cycle"]))):
            continue                                   # a new listing still on its way: said once it is up
        sites = []
        for mp in ORDER:
            row = next((r for r in rows if r["marketplace"] == mp), None)
            listing = db.listing(iid, mp)
            if row is not None and listing is not None and listing["price"]:
                sites.append(f"{crosslist.LABEL[mp]} ${int(listing['price'])}")
        if sites:
            parts.append(f"{pricedrop.short_name(db, iid)} — " + " · ".join(sites))
        if db.conn.execute("SELECT 1 FROM relist_sites WHERE item_id=? AND cycle=? AND marketplace='ebay' AND "
                           "state=? AND why LIKE '%free listings%'", (iid, rows[0]["cycle"], SKIPPED)).fetchone():
            no_ebay += 1
    if not parts:
        return None
    tail = (f" eBay waits for next month for {no_ebay} of them: this month's free listings are used up."
            if no_ebay else "")
    return "♻️ Fresh listings today (her prices): " + "; ".join(parts) + " (links on the cards)." + tail


LINE_LATEST = (21, 30)                       # the day's line waits for the day's items until 9:30 PM at the latest


def announce(s: Settings | None, db: DB, now: datetime | None = None) -> str | None:
    """ONE silent group line a day, once the items started today are settled — every site of theirs deleted and
    posted again, or left — and 9:30 PM New York at the latest (live 2026-11-27: at 8:20 PM it went with the one item
    done by then)."""
    now = now or _now()
    day = local_day(s, now)
    if db.kv_get(SAID) == day or not relisted_today(s, db, now):
        return None
    under_way = sum(1 for r in db.conn.execute(
        "SELECT c.started_at FROM relist_sites s JOIN relist_cycles c ON c.item_id=s.item_id AND c.cycle=s.cycle "
        "WHERE c.state='running' AND s.state IN (?, ?)", (DUE, DELETED))
        if (t := _t(r[0])) is not None and local_day(s, t) == day)
    local = now.astimezone(_tz(s))
    if under_way and (local.hour, local.minute) < LINE_LATEST:
        return None
    text = day_line(s, db, now)
    if text is None:
        return None
    db.kv_set(SAID, day)
    try:
        import html

        from thrift_agent.ebay import backfill
        backfill._to_group(s, html.escape(text, quote=False), silent=True)     # the group's HTML: a title's "&"
    except Exception as e:  # noqa: BLE001 — it never left: said with tomorrow's
        db.kv_set(SAID, "")
        db.log(None, "relist_line_failed", {"error": f"{type(e).__name__}: {e}"[:200]})
        return None
    db.log(None, "relist_said", {"day": day, "text": text[:500]})
    return text


def beat(s: Settings | None, db: DB, now: datetime | None = None) -> dict:
    """For the heartbeat (thrift-api's 9 PM "Today: … · 7 relisted"): the items relisted today, and how many wait."""
    try:
        return {"today": len(relisted_today(s, db, now)), "day": local_day(s, now), "running": db.conn.execute(
            "SELECT COUNT(*) FROM relist_cycles WHERE state='running'").fetchone()[0]}
    except Exception:  # noqa: BLE001 — the heartbeat never fails for it
        return {}


# ---------------------------------------------------------------- her word, the roll-out plan, the status

def exclude(db: DB, iid: str) -> int:
    """'no relist' on the item's card: never relisted by the cycle; a cycle under way stops for the sites not yet
    deleted (a listing already deleted still gets its new one). Returns how many sites were called off."""
    db.set_item(iid, no_relist=_iso(_now()))
    n = 0
    for r in db.conn.execute("SELECT * FROM relist_sites s WHERE item_id=? AND state IN (?, ?)",
                             (iid, DUE, SKIPPED)).fetchall():
        _set(db, r, state=LEFT, why="the owner said no relist")
        n += 1
        _settle(db, iid, r["cycle"])
    db.log(iid, "relist_excluded", {"called_off": n})
    return n


KEEP = "relist_keep_lower"                    # kv: {item: [sites]} — her hand-lowered price stays at the relist
KEEP_LOWER = re.compile(r"^\s*keep\s+(?:her|my|the|your)?\s*lower\s+prices?\b[\s:,—-]*(.*)$", re.I | re.S)


def kept_lower(db: DB) -> dict:
    data = loads(db.kv_get(KEEP)) or {}
    return data if isinstance(data, dict) else {}


def keep_lower(db: DB, words: str):
    """The owner's "keep her lower price <words of the title>": the ONE posted item whose title holds every word and
    that has a price she lowered by hand on a site → those sites keep it at the relist. Returns (item, title,
    sites), "several" or None."""
    want = [w for w in re.findall(r"[a-z0-9]+", (words or "").lower()) if len(w) > 1]
    if not want:
        return None
    hits = []
    for it in db.conn.execute("SELECT * FROM items WHERE status IN ('posted', 'ready')").fetchall():
        title = title_of(db, it["id"])
        have = set(re.findall(r"[a-z0-9]+", title.lower()))
        if not all(w in have for w in want):
            continue
        sites = [r["marketplace"] for r in db.listings_for(it["id"])
                 if r["status"] == "posted" and r["url"] and own_price(db, it, r, kept={}).get("hand_cut")]
        if sites:
            hits.append((it["id"], title, sites))
    if len(hits) != 1:
        return "several" if hits else None
    _keep(db, hits[0][0], hits[0][2], "her words")
    return hits[0]


def _keep(db: DB, iid: str, sites: list[str], by: str) -> None:
    with db.tx():
        data = kept_lower(db)
        data[iid] = sorted(set(data.get(iid) or []) | set(sites))
        db.kv_set(KEEP, json.dumps(data))
    for r in db.conn.execute("SELECT * FROM relist_sites WHERE item_id=? AND state IN (?, ?)",
                             (iid, DUE, SKIPPED)).fetchall():           # a cycle under way: its price follows
        listing = db.listing(iid, r["marketplace"])
        if listing is not None and r["marketplace"] in sites:
            _set(db, r, price=own_price(db, db.item(iid), listing)["price"])
    db.log(iid, "relist_keep_lower", {"sites": sites, "by": by})


def keep_item(db: DB, iid: str) -> list[str]:
    """`thrift relist-cycle --keep-lower <item>` — the CLI's twin of her "keep her lower price …", for one item by
    its id: every site where she lowered its price by hand keeps HER price at the relist. Returns those sites ([]:
    no price of hers below its own on any site — nothing kept). Raises ValueError for an unknown item."""
    it = db.item(iid)
    if it is None:
        raise ValueError(f"unknown item {iid}")
    sites = [r["marketplace"] for r in _live_rows(db, iid) if own_price(db, it, r, kept={}).get("hand_cut")]
    if sites:
        _keep(db, iid, sites, "cli")
    return sites


def rollout(s: Settings | None, db: DB, now: datetime | None = None) -> dict:
    """The roll-out as it stands: every item due now (the longest overdue first) with her own price on each of its
    sites, the first day's items, the days it takes at `per_day`, the items whose hand cut would be undone, the
    sites not ready, and the items never touched."""
    now = now or _now()
    waiting = due(s, db, now)
    per = per_day(s) or PER_DAY
    items = []
    by_site = {mp: 0 for mp in ORDER}
    young = {mp: 0 for mp in ORDER}
    for iid, when in waiting:
        it = db.item(iid)
        sites = {}
        for r in _live_rows(db, iid):
            why = stays(r, now)
            if why is not None and str(r["error"] or "").startswith(HAND):
                sites[r["marketplace"]] = {"hers": True}
                continue
            sites[r["marketplace"]] = own_price(db, it, r)
            if why is not None:                        # not a month old itself: it stays for this cycle
                sites[r["marketplace"]]["stays"] = why
                young[r["marketplace"]] += 1
            else:
                by_site[r["marketplace"]] += 1
        items.append({"item": iid, "title": title_of(db, iid), "due": _iso(when),
                      "days_over": max(0, (now - when).days), "approved": int(it["owner_price"] or 0), "sites": sites})
    never = [(it["id"], why) for it in db.conn.execute("SELECT * FROM items WHERE status='posted'").fetchall()
             if (why := excluded(db, it)) is not None and "test" not in why]
    going = lambda v: not v.get("hers") and not v.get("stays")      # noqa: E731 — a listing this cycle posts again
    return {"at": _iso(now), "due": len(items), "per_day": per, "days": math.ceil(len(items) / per) if items else 0,
            "by_site": by_site, "young": young, "items": items, "first": items[:per], "not_ready": not_ready(s, db),
            "hand_cuts": [(i["item"], i["title"], mp, v.get("hand", v["live"]), v["live"], v["shown"]) for i in items
                          for mp, v in i["sites"].items() if going(v) and v.get("hand_cut")],
            "hand_raises": [(i["item"], i["title"], mp, v["live"], v["shown"]) for i in items
                            for mp, v in i["sites"].items() if going(v) and v.get("hand_raise")],
            "kept": [(i["item"], i["title"], mp, v["shown"], i["approved"]) for i in items
                     for mp, v in i["sites"].items() if going(v) and v.get("kept_lower")],
            "never": never, "on": on(s, now), "start": s.get("relist_cycle.start") if s is not None else None}


def _money(v) -> str:
    try:
        return f"${int(round(float(v)))}"
    except (TypeError, ValueError):
        return "?"


def rollout_text(plan_: dict) -> str:
    """The roll-out plan for the owner's private chat: how many are due per site, the first day's items with their
    prices, how long it takes, and each item where a price she lowered by hand would go back up."""
    lines = [f"♻️ The 30-day relist — the plan before it is switched on. {plan_['due']} item"
             f"{'s are' if plan_['due'] != 1 else ' is'} over 30 days old and unsold: "
             + " · ".join(f"{crosslist.LABEL[mp]} {n}" for mp, n in plan_["by_site"].items() if n)
             + f" listings. At {plan_['per_day']} items a day, oldest first, that takes {plan_['days']} day"
             f"{'s' if plan_['days'] != 1 else ''}; each is deleted and posted again as new at your own price "
             "(never a price the agent dropped)."]
    if (young := {mp: n for mp, n in (plan_.get("young") or {}).items() if n}):
        lines.append("")
        lines.append("Not a month old themselves, so they stay as they are and go with each item's next cycle: "
                     + " · ".join(f"{n} {crosslist.LABEL[mp]} listing{'s' if n != 1 else ''}"
                                  for mp, n in young.items()) + ".")
    if plan_["first"]:
        lines.append("")
        lines.append(f"The first day's {len(plan_['first'])}:")
        for n, i in enumerate(plan_["first"], 1):
            prices = " · ".join(f"{crosslist.LABEL[mp]} {_money(v['shown'])}" for mp, v in i["sites"].items()
                                if not v.get("hers") and not v.get("stays"))
            lines.append(f"{n}. {i['title'][:48]} — {prices}")
    if plan_["hand_cuts"]:
        lines.append("")
        lines.append("A price you lowered by hand goes back up to the approved one — reply “keep her lower price” "
                     "with the item's name to keep yours:")
        for _iid, title, mp, hand, live, shown in plan_["hand_cuts"]:
            was = f"you set {_money(hand)}" + (f", {_money(live)} now" if live is not None and abs(live - hand) >= 0.5
                                               else "")
            lines.append(f"• {title[:44]} — {crosslist.LABEL[mp]}: {was} → {_money(shown)}")
    if plan_.get("kept"):
        lines.append("")
        lines.append("Kept at your own lower price for now — these look like a card price you corrected by hand. "
                     "Were they corrections? Reply “price <amount>” to the item's card and that is its price on "
                     "every site; say so here if it should go back up to the card price instead:")
        for _iid, title, mp, shown, approved in plan_["kept"]:
            lines.append(f"• {title[:44]} — {crosslist.LABEL[mp]} {_money(shown)} (the card says {_money(approved)})")
    if plan_["hand_raises"]:
        lines.append("")
        lines.append("A price you raised by hand is kept: " + "; ".join(
            f"{title[:34]} ({crosslist.LABEL[mp]} {_money(shown)})"
            for _iid, title, mp, _live, shown in plan_["hand_raises"]) + ".")
    if plan_["not_ready"]:
        lines.append("")
        lines.append("Not deleted there yet — each site's delete is practised first (its dialog opened, "
                     "Cancel pressed); the other sites go ahead: " + "; ".join(f"{crosslist.LABEL[mp]}: {why}"
                                                                         for mp, why in plan_["not_ready"].items()) + ".")
    if plan_["never"]:
        lines.append("")
        lines.append(f"Never touched: {len(plan_['never'])} item{'s' if len(plan_['never']) != 1 else ''} you "
                     "excluded, your own hand-made listings, and anything sold.")
    lines.append("")
    lines.append("Reply “no relist” to an item's card to keep it out.")
    return "\n".join(lines)


# ---------------------------------------------------------------- a site's interest reader proven live (asked for)

CHECKS = "relist_reader_checks"              # kv: [site] — `thrift relist-cycle --check-reader <site>`
CHECK_ON = 3                                 # the live listings a check reads


def request_reader_check(db: DB, site: str) -> None:
    with db.tx():
        sites = [x for x in loads(db.kv_get(CHECKS)) or [] if x != site] + [site]
        db.kv_set(CHECKS, json.dumps(sites))
    db.log(None, "relist_reader_check_asked", {"site": site})


def reader_proven(looks: list[dict]) -> tuple[bool, str | None]:
    """A site's look proven on the live site (pure): every listing read came back live and OURS with nothing it
    couldn't read ("unknown" empty) — at least two listings, or every one there was. A busy one counts (its reader
    worked)."""
    if not looks:
        return False, "no live listing of ours there to read"
    for look in looks:
        if look.get("error"):
            return False, look["error"]
        if look.get("state") != "live" or look.get("ours") is False:
            return False, look.get("why") or f"a listing read {look.get('state')}, not live and ours"
        if look.get("unknown"):
            return False, "; ".join(look["unknown"])
    return True, None


async def serve_reader_check(s: Settings, db: DB, site: str, poster, ctx=None, now: datetime | None = None) -> bool:
    """The site's interest reader proven on the live site, when asked for: its look (`relistsites`) made on up to
    CHECK_ON live listings of ours — the longest overdue first, else the oldest — READ ONLY, nothing pressed. All of
    them answered in full → the reader is recorded (kv `relist_readers`: the gate opens for that part); else nothing
    is recorded and the first thing it couldn't read is said. ONE private line. True when it ran."""
    from thrift_agent import relistsites
    from thrift_agent.post.base import AccountBlocked
    now = now or _now()
    if site not in (loads(db.kv_get(CHECKS)) or []):
        return False
    with db.tx():
        sites = loads(db.kv_get(CHECKS)) or []
        if site not in sites:
            return False
        db.kv_set(CHECKS, json.dumps([x for x in sites if x != site]))
    adapter = relistsites.ADAPTERS[site]
    overdue = [iid for iid, _when in due(s, db, now)]
    rows = [r for r in db.conn.execute("SELECT * FROM listings WHERE marketplace=? AND status='posted' AND url IS NOT "
                                       "NULL ORDER BY posted_at", (site,)).fetchall()
            if not str(r["error"] or "").startswith(HAND)]
    rows.sort(key=lambda r: (r["item_id"] not in overdue, overdue.index(r["item_id"]) if r["item_id"] in overdue else 0))
    looks = []
    for row in rows[:CHECK_ON]:
        try:
            looks.append(await adapter.look(s, db, poster, ctx, row, title_of(db, row["item_id"]), now))
        except AccountBlocked:
            raise
        except Exception as e:  # noqa: BLE001 — said: nothing recorded
            looks.append({"error": f"{type(e).__name__}: {e}"[:200]})
    ok, why = reader_proven(looks)
    name = crosslist.LABEL.get(site, site)
    held = None
    cached = getattr(poster, "_bundles", None)       # Poshmark: the one bundles read the looks made — how many of
    if site == "poshmark" and cached and not cached[1].get("error"):   # the DUE listings a buyer's bundle holds
        from thrift_agent.db import listing_id_from
        ids = cached[1].get("ids") or set()
        due_ids = [listing_id_from("poshmark", r["url"]) for r in rows if r["item_id"] in overdue]
        held = {"due": len(due_ids), "in_bundles": sum(1 for x in due_ids if x in ids),
                **{k: v for k, v in cached[1].items() if k != "ids"}}      # everything the read said, but no id
    if ok:
        with db.tx():
            data = loads(db.kv_get(relistsites.READERS)) or {}
            data[site] = {"at": _iso(now), "listings": len(looks),
                          "busy": sum(1 for x in looks if x.get("busy"))}
            db.kv_set(relistsites.READERS, json.dumps(data))
        notify.say(f"🧪 {name}'s buyers' interest read on {len(looks)} live listings of ours — every one read in full "
                   f"({sum(1 for x in looks if x.get('busy'))} with a buyer in the middle). Recorded: the 30-day "
                   "relist may read it before a delete there."
                   + (f" Buyers' bundles: {held['bundles']} of {held['total']} read; {held['in_bundles']} of the "
                      f"{held['due']} listings due for their relist sit in one (each waits while it does)."
                      if held else ""))
    else:
        notify.say(f"🧪 {name}'s buyers' interest couldn't be read in full ({why}) — nothing recorded; no listing "
                   "is deleted there until it can.")
    db.log(None, "relist_reader_check", {"site": site, "ok": ok, "why": why, "bundles": held, "looks": [
        {k: x.get(k) for k in ("state", "ours", "busy", "unknown", "error")} for x in looks]})
    return True


# ---------------------------------------------------------------- the practice run (asked for; the running poster's)

REQUESTS = "relist_requests"                 # kv: [{"site", "item"}] — `thrift relist-cycle --practice <site>`


def request_practice(db: DB, site: str, item: str | None = None) -> None:
    with db.tx():
        reqs = loads(db.kv_get(REQUESTS)) or []
        reqs = [r for r in reqs if r.get("site") != site] + [{"site": site, "item": item}]
        db.kv_set(REQUESTS, json.dumps(reqs))
    db.log(item, "relist_practice_asked", {"site": site})


async def serve_practice(s: Settings, db: DB, site: str, poster, ctx=None, shots: Path | None = None,
                         now: datetime | None = None) -> bool:
    """The site's practice run, when one was asked for: on the longest-overdue item of ours that is live there and
    that no buyer is seen in the middle of — so that even a delete nobody expected (a site whose Delete has no
    dialog) is that item's own due relist: its row then goes back in line at once and it is said privately. The
    dialog's buttons are recorded, Cancel pressed, the listing read again. ONE private line. True when it ran."""
    from thrift_agent import relistsites
    from thrift_agent.post.base import AccountBlocked
    now = now or _now()
    if not any(r.get("site") == site for r in loads(db.kv_get(REQUESTS)) or []):
        return False                                   # (asked on every idle turn: a plain read, no write lock)
    with db.tx():
        reqs = loads(db.kv_get(REQUESTS)) or []
        mine = [r for r in reqs if r.get("site") == site]
        if mine:
            db.kv_set(REQUESTS, json.dumps([r for r in reqs if r.get("site") != site]))
    if not mine:
        return False
    adapter = relistsites.ADAPTERS[site]
    name = crosslist.LABEL.get(site, site)
    if not adapter.needs_practice:
        record_practice(db, site, {"ok": True, "window": {}, "why": "no dialog on this site (its API)"})
        notify.say(f"🧪 {name} needs no practice run: its listings are ended through its API.")
        return True
    wanted = mine[-1].get("item")
    pool = [wanted] if wanted else [iid for iid, _when in due(s, db, now)]
    chosen = why_none = None
    for iid in pool[:12]:
        listing = db.listing(iid, site)
        if listing is None or listing["status"] != "posted" or not listing["url"] or \
                str(listing["error"] or "").startswith(HAND):
            continue
        try:
            seen = await adapter.look(s, db, poster, ctx, listing, title_of(db, iid), now)
        except AccountBlocked:
            raise
        except Exception as e:  # noqa: BLE001
            why_none = f"{type(e).__name__}: {e}"[:200]
            continue
        if seen.get("state") == "live" and seen.get("ours") is not False and not seen.get("busy"):
            chosen = (iid, listing)
            break
        why_none = seen.get("why") or "; ".join(seen.get("busy") or []) or "not live there"
    if chosen is None:
        notify.say(f"🧪 {name}'s practice run didn't start: no overdue listing of ours there is free for it "
                   f"({why_none or 'none is due'}).")
        return True
    iid, listing = chosen
    title = title_of(db, iid)
    try:
        got = await adapter.practice(s, db, poster, ctx, listing, shots)
    except AccountBlocked:
        raise
    except Exception as e:  # noqa: BLE001
        got = {"ok": False, "why": f"{type(e).__name__}: {e}"[:300], "window": {}}
    record_practice(db, site, {"ok": bool(got.get("ok")), "why": got.get("why"), "window": got.get("window") or {},
                               "item": iid, "shot": got.get("shot")})
    buttons = ", ".join((got.get("window") or {}).get("buttons") or []) or "none"
    if got.get("deleted"):                             # nobody expected it: that item's own due relist, at once
        when = next((w for i, w in due(s, db, now) if i == iid), now)
        if start(s, db, iid, when, now) is not None:
            row = db.conn.execute("SELECT * FROM relist_sites WHERE item_id=? AND marketplace=? AND state=?",
                                  (iid, site, DUE)).fetchone()
            if row is not None:
                _requeue(s, db, row, now)
        notify.say(f"⚠️ {name}'s practice run on {title} DELETED the listing — no dialog came up to cancel "
                   f"({got.get('why')}). It was overdue for its fresh listing; it is being posted again now. "
                   "Nothing else is deleted there until this is looked at.")
        return True
    notify.say(f"🧪 {name}'s delete dialog on {title}: buttons {buttons} — Cancel pressed, nothing deleted. "
               + ("Practice run passed." if got.get("ok") else f"Practice run NOT passed: {got.get('why')}."))
    return True


# ---------------------------------------------------------------- recording a site's page (read only; asked for)

RECORDS = "relist_records"                   # kv: [{"site", "url", "candidates"}] — `thrift relist-cycle --record`
HOSTS = {"poshmark": "poshmark.com", "depop": "depop.com", "vinted": "vinted.com"}
NEVER_OPEN = ("/news",)                      # Poshmark's /news/… marks her notifications seen (WO38)
KEEP_LINKS = ("/sellinghub", "/messages", "/offers", "/selling", "/inbox", "/my_orders")


def record_url(site: str, url: str) -> str:
    """The address a recording may open: https on the site's own host, never a page that marks something seen.
    Raises ValueError otherwise."""
    from urllib.parse import urlsplit
    host = HOSTS.get(site)
    if host is None:
        raise ValueError(f"no page recording for {site}")
    u = urlsplit(url if "://" in url else f"https://{'' if site == 'poshmark' else 'www.'}{host}/{url.lstrip('/')}")
    if u.scheme != "https" or not (u.hostname == host or str(u.hostname).endswith(f".{host}")):
        raise ValueError(f"not an address of {crosslist.LABEL.get(site, site)}: {url}")
    if any(u.path.startswith(x) for x in NEVER_OPEN):
        raise ValueError(f"{u.path} is never opened (it marks her notifications seen)")
    return u.geturl()


def request_record(db: DB, site: str, url: str, candidates: list[str] | None = None) -> str:
    url = record_url(site, url)
    candidates = [record_url(site, c) for c in candidates or []]
    with db.tx():
        reqs = loads(db.kv_get(RECORDS)) or []
        db.kv_set(RECORDS, json.dumps([*reqs, {"site": site, "url": url, "candidates": candidates}]))
    db.log(None, "relist_record_asked", {"site": site, "url": url})
    return url


async def serve_record(s: Settings, db: DB, site: str, poster, ctx=None) -> bool:
    """A page recording that was asked for (`thrift relist-cycle --record <site> --url …`), by the site's own worker:
    the page READ — nothing clicked, typed or pictured — with the orders' probe (thrift_agent/orders.py: every
    document scrubbed to shapes, flags and counts; no name, no words of a person's), kept beside the DB in
    `relist_probe/<site>-<time>.json`. It is how a reader the cycle's gate needs (Poshmark: a buyer's bundle; Depop:
    offers and messages) is found on the live site before it is written. True when one was made."""
    if not any(r.get("site") == site for r in loads(db.kv_get(RECORDS)) or []):
        return False
    with db.tx():
        reqs = loads(db.kv_get(RECORDS)) or []
        mine = next((r for r in reqs if r.get("site") == site), None)
        if mine is not None:
            reqs.remove(mine)
            db.kv_set(RECORDS, json.dumps(reqs))
    if mine is None:
        return False
    from thrift_agent import orders
    from thrift_agent.post.base import AccountBlocked
    try:
        url = record_url(site, mine["url"])
        if site == "poshmark":
            got = await orders.probe_page(ctx, url)
        else:
            cands = [record_url(site, c) for c in mine.get("candidates") or []]
            got = await orders.probe_extension(poster, url, known=[], candidates=cands, read_own=not cands)
            for drop in ("rows", "status_texts", "title"):          # a row's text, a page's title: a person's maybe
                got.pop(drop, None)
            got["links"] = {k: v for k, v in (got.get("links") or {}).items() if k.startswith(KEEP_LINKS)}
            for part in ("resources", "documents", "candidates"):  # the page scrubbed them; here: shapes only
                for entry in got.get(part) or []:
                    if isinstance(entry, dict) and "json" in entry:
                        entry["json"] = orders.shapes_only(entry["json"])
    except AccountBlocked:
        raise
    except Exception as e:  # noqa: BLE001 — said in the file: the next address is asked for by hand
        got = {"site": site, "error": f"{type(e).__name__}: {e}"[:300]}
    got["asked"] = {"url": mine["url"], "candidates": mine.get("candidates") or []}
    folder = s.path("db").parent / "relist_probe"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{site}-{_now().astimezone(_tz(s)):%m%d-%H%M%S}.json"
    path.write_text(json.dumps(got, indent=1, ensure_ascii=False, default=str), encoding="utf-8")
    db.log(None, "relist_recorded", {"site": site, "url": mine["url"], "file": path.name, "error": got.get("error")})
    return True


def doctor_lines(s: Settings | None, db: DB, now: datetime | None = None) -> list[str]:
    """`thrift doctor` (and her "doctor" reply): the cycle's switch, how many items are due, the cycles under way,
    and each site that isn't ready for a delete yet."""
    now = now or _now()
    if on(s, now):
        switch = "on"
    elif s is not None and s.get("relist_cycle.enabled", False):
        switch = f"on from {s.get('relist_cycle.start')}"
    else:
        switch = "off"
    n = len(due(s, db, now))
    running = db.conn.execute("SELECT COUNT(*) FROM relist_cycles WHERE state='running'").fetchone()[0]
    out = [f"♻️ 30-day relist: {switch} · {n} item{'s' if n != 1 else ''} due · {running} under way"]
    if (missing := not_ready(s, db)):
        out.append("  not ready (its listings wait until its delete is practised; the other sites go ahead): "
                   + "; ".join(f"{crosslist.LABEL[mp]} — {why}" for mp, why in missing.items()))
    return out


def status(db: DB) -> dict:
    """For `thrift relist-cycle --status` and the report."""
    cycles = [dict(r) for r in db.conn.execute("SELECT * FROM relist_cycles ORDER BY started_at DESC LIMIT 60")]
    sites = [dict(r) for r in db.conn.execute("SELECT * FROM relist_sites ORDER BY updated_at DESC LIMIT 240")]
    return {"practice": practices(db), "cycles": cycles, "sites": sites}
