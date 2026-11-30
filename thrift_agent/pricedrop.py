"""WO71 — the 30-day cycle (the owner, 2026-11-27): an item live on all its sites for 14 days and not sold is 10%
cheaper on every site — ONE cut, never a second; at day 30, still unsold, it is deleted on every site and posted again
as a new listing at her own price, and the cycle starts over from the new listing. It replaces WO41's schedule (the
owner, 2026-10-17: 10% at day 30, 10% again at day 60, then never); the mechanics of a cut are WO41's, unchanged. The
relist itself is `thrift_agent/relistcycle.py`'s: this module makes the cut and says when the relist is due
(`relist_due`).

- The clock (`clock`, `clock_of`): the moment the item was live on EVERY site it is meant to be on — the last site's
  posted_at (hand-listed rows count with their recorded date; a backfilled item's clock is when it reached all three,
  not its old Poshmark date). A site that never goes live (failed, skipped, a dry run): the clock starts 7 days after
  the item's first live site. An eBay listing the backfill added later never moves it (WO57 §5).
- The cut (`plan`): due `CUT_AFTER` (14 days) after the clock, one row per live site, once a cycle
  (`items.drop_stage` 0 → 1, taken in ONE statement). An item already 30 days past its clock with no cut gets none —
  the relist is what is due, and a cut hours before a new listing at her full price would be pointless (the roll-out:
  most live items were older than 30 days). An item that had WO41's cut(s) gets no further one until it is listed
  again.
- A new cycle (`_relisted`): a site posted again after its cut was made (the listing's posted_at is later than the
  site's latest cut row — the 30-day relist does that on every site) → `drop_stage` back to 0; the clock is the new
  listings' own, the cut comes 14 days after it, the relist 30. A listing is never cut twice (`_uncut`): a cycle's
  rows go only to the sites whose present listing has had no automatic cut.
- Who is cut (`why_not`): for sale on its sites by our records (`not_for_sale`: live, not sold anywhere — no
  take-down, no listing sold / delisted; Hidden and Not For Sale are 'delisted'), not excluded by the owner ('no
  drop'); on the site itself, for sale (Poshmark), not reserved or hidden (Vinted), not sold (Depop) — read right
  before the change.
- The relist's date (`relist_due`): the clock + `RELIST_AFTER` (30 days), for an item still for sale on its sites
  (`not_for_sale`). Her 'no drop' stops the cut, never the relist (her word for that is 'no relist', relistcycle's).
- The price (`dropped`): per site, from that site's own live price (read before the change — a price she changed by
  hand counts), whole dollars rounded DOWN from 90% ($25 → $22, $95 → $85, $110 → $99): every cut is 10% or more (a
  Poshmark drop of 10% notifies the likers). A site under `price_drop.floor` (off by default) or its own minimum is
  skipped — never a smaller cut. Nothing else on the listing changes.
- The work (`run_one`, from each site worker on an idle turn, at any hour outside the owner's quiet hours (WO54) —
  take-downs and new listings first): one row per item, site and cycle; the price read, the edit page filled, the ONE
  Save, the site's own data
  read until it shows the new price. Unclear → `unconfirmed`: read again before anything else, never a second Save
  without that read. A failure is tried again the next window (6 hours later); 3 → the owner is asked in the private
  chat. A sale that arrives mid-drop (GET /tasks asked once more right before the Save) stops it.
- The group (`announce`): ONE line a day once the day's drops are done — "🔻 Prices down 10% today: … $25 → $22 · …";
  nothing on a day without drops. No "(last drop)" any more: there is only one cut.
- Old records: WO41's second cut is stage `auto_2` in `price_changes` (`CUTS`). It is never made again; the rows stay
  as they are, are synced and shown like any other."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from thrift_agent import crosslist, notify
from thrift_agent.config import Settings
from thrift_agent.db import DB
from thrift_agent.ebay import prices as ebay_prices

STAGES = ("auto_1",)                      # WO71: ONE cut a cycle — never a second
CUTS = ("auto_1", "auto_2")               # every automatic cut a record may carry: auto_2 was WO41's second cut (day
#                                           60) — in old rows only, never made again
CUT_AFTER = timedelta(days=14)            # live on all sites → the cut
RELIST_AFTER = timedelta(days=30)         # live on all sites → deleted everywhere and listed again (relistcycle.py)
NEVER_LIVE = timedelta(days=7)            # a site that never goes live: the clock starts this long after the first
RETRY_AFTER = timedelta(hours=6)          # a failed attempt: tried again the next window
RECHECK_AFTER = timedelta(minutes=5)      # saved, the site's data not showing it yet: read again
MAX_ATTEMPTS = 3
PERCENT = 10
SITE_MIN = {"poshmark": 3, "depop": 1, "vinted": 1, "ebay": 1}    # each site's own lowest price
OPEN = ("pending", "saving", "unconfirmed")
SAID = "price_drop_said"                  # kv: the local day the group's line went out
NO_DROP = re.compile(r"^\s*no[\s-]*(price[\s-]*)?drops?\s*[.!]?\s*$", re.I)
NO_DROP_SAID = "the owner said no drop"   # the one reason that stops a cut alone: never the relist, never her price


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds") if t else None


def _t(value) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def dropped(price: float | int | str) -> int:
    """90% of the price in whole dollars, rounded down: every cut is 10% or more."""
    return int((Decimal(str(price)) * Decimal(100 - PERCENT) / Decimal(100)).to_integral_value(rounding=ROUND_FLOOR))


def floor_of(s: Settings | None) -> float | None:
    value = s.get("price_drop.floor") if s is not None else None
    try:
        return float(value) if value not in (None, "", False) else None
    except (TypeError, ValueError):
        return None


def too_low(site: str, new: float, floor: float | None) -> str | None:
    """Why `new` can't be listed on the site (its own minimum, the owner's floor), else None."""
    if new < SITE_MIN.get(site, 1):
        return f"${new:g} is under {crosslist.LABEL.get(site, site)}'s minimum ${SITE_MIN.get(site, 1)}"
    if floor is not None and new < floor:
        return f"${new:g} is under the floor ${floor:g}"
    return None


# ---------------------------------------------------------------- the clock and the stages

def clock(rows, now: datetime | None = None) -> datetime | None:
    """When the item was live on every site it is meant to be on: the last posted_at; with a site not live (yet, or
    never), 7 days after the first live site — None until then."""
    now = now or _now()
    live = [t for r in rows if r["status"] == "posted" and (t := _t(r["posted_at"]))]
    if not live:
        return None
    if all(r["status"] in ("posted", "delisted", "sold") for r in rows):
        return max(live)
    start = min(live) + NEVER_LIVE
    return start if now >= start else None


def clock_of(db: DB, iid: str, rows, now: datetime | None = None,
             backfilled: set[str] | None = None) -> datetime | None:
    """The item's clock as the cut (`plan`) and the relist's date (`relist_due`) both read it: `clock` over its
    listings, an eBay listing the backfill added later left out — WO57 §5: it never moves the clock. `backfilled`: the
    backfill's items when the caller already holds them (`plan`, once for all items)."""
    if backfilled is None:
        from thrift_agent.ebay import backfill as ebay_backfill
        backfilled = ebay_backfill.items(db)
    from thrift_agent import imports              # WO73: her own listings' old dates never count (her Poshmark
    skip = imports.clock_skip(db, iid, rows)      # listing went up in May): the clock starts on the item's new sites
    return clock([r for r in rows if not (r["marketplace"] == "ebay" and iid in backfilled)
                  and r["marketplace"] not in skip], now)


def not_for_sale(db: DB, it, rows=None) -> str | None:
    """Why the item isn't for sale on its sites by our own records (None: it is) — not posted, sold, taken down, live
    nowhere. It stops a cut, her own price change and the 30-day relist alike. Her 'no drop' is not here: that stops
    the cut alone (`why_not`)."""
    if it is None:
        return "no such item"
    rows = rows if rows is not None else db.listings_for(it["id"])
    if it["status"] != "posted":
        return f"the item is {it['status']}"
    # WO56 §0.3: a listing merely gone from one site (its own data: 404, removed — "gone from …") is no sale and no
    # take-down: the item is still for sale on its other sites, and drops there
    if [r for r in rows if r["status"] == "sold" or (r["status"] == "delisted"
                                                     and not str(r["error"] or "").startswith("gone from "))]:
        return "sold or taken down on a site"
    if db.conn.execute("SELECT 1 FROM takedowns WHERE item_id=?", (it["id"],)).fetchone():
        return "sold (a take-down was made)"
    if not [r for r in rows if r["status"] == "posted" and r["url"]]:
        return "not live on any site"
    return None


def why_not(db: DB, it, rows=None) -> str | None:
    """Why the item gets no cut now (None: it may be cut) — from our own records; the site is read before the change.
    `not_for_sale`'s reasons first, then the one that is the cut's alone: her 'no drop'."""
    if why := not_for_sale(db, it, rows):
        return why
    return NO_DROP_SAID if it["no_drop"] else None


def relist_due(db: DB, it, rows=None, now: datetime | None = None) -> datetime | None:
    """WO71: the moment the item is due for its 30-day relist (deleted on every site, posted again as a new listing at
    her own price — `thrift_agent/relistcycle.py` does it; this is only the date): its clock + `RELIST_AFTER`, the
    same clock the cut counts from (`clock_of`). Past or still to come — the caller compares it with its own now.
    None while there is no clock yet, and for an item that isn't for sale on its sites (`not_for_sale`: sold, taken
    down, not posted). Her 'no drop' never stops it: that word is about the cut. Nothing is written. Once the item is
    live again as new listings their posted_at are its clock, so the next date follows by itself."""
    if it is None:
        return None
    rows = rows if rows is not None else db.listings_for(it["id"])
    if not_for_sale(db, it, rows):
        return None
    start = clock_of(db, it["id"], rows, now)
    return start + RELIST_AFTER if start is not None else None


def _last_cut(db: DB, iid: str, site: str) -> datetime | None:
    """When the item's latest automatic cut on the site was planned (WO71's one, WO41's two; never a dry run, never
    her own price) — None: never one there."""
    made = [t for (at,) in db.conn.execute(
        f"SELECT created_at FROM price_changes WHERE item_id=? AND marketplace=? AND dry=0 AND stage IN "
        f"({','.join('?' * len(CUTS))})", (iid, site, *CUTS)).fetchall() if (t := _t(at))]
    return max(made) if made else None


def _uncut(db: DB, iid: str, r) -> bool:
    """The site's present listing has had no automatic cut: none was ever planned there, or the last one before this
    listing was posted. A listing is never cut twice, whatever the clock says (one site posted again by itself beside
    a site that never went live keeps the item's old clock: only the new listing gets the new cycle's row)."""
    posted, made = _t(r["posted_at"]), _last_cut(db, iid, r["marketplace"])
    return made is None or (posted is not None and posted > made)


def _relisted(db: DB, iid: str, rows) -> bool:
    """A site posted again after its cut was made (a new listing after a delete — the 30-day relist does that on every
    site): a new cycle. The site's LATEST cut is the one compared — WO41 compared the first ever made there, so from
    the second cycle on the new cycle's own cut read as one more relist, on every plan."""
    for r in rows:
        posted = _t(r["posted_at"])
        if r["status"] != "posted" or posted is None:
            continue
        made = _last_cut(db, iid, r["marketplace"])
        if made and posted > made:
            return True
    return False


def plan(db: DB, now: datetime | None = None, item: str | None = None, force: bool = False,
         hold: bool = False) -> list[str]:
    """Every live item's clock, stage and cut date brought up to date; a cut that is due (or `force`d — `thrift
    price-drop --now`, whatever the day) gets one row per live site. Returns 'item:stage' for each cut started.
    `items.next_drop_at` is the cut's date while one is still to come, else None. `hold`: the dates are kept up to
    date and NO cut is started (her own `--now` aside) — the day-14 schedule waits for the 30-day cycle's switch
    (`relistcycle.cuts_on`): installing the code changes no price on any site."""
    now = now or _now()
    started = []
    from thrift_agent.ebay import backfill as ebay_backfill
    backfilled = ebay_backfill.items(db)
    sql = "SELECT * FROM items WHERE status='posted'" + (" AND id=?" if item else "")
    for it in db.conn.execute(sql, (item,) if item else ()).fetchall():
        iid, rows = it["id"], db.listings_for(it["id"])
        stage = int(it["drop_stage"] or 0)
        if stage and _relisted(db, iid, rows):
            stage = 0
            db.set_item(iid, drop_stage=0, last_drop_at=None)
            db.log(iid, "price_drop_clock", {"why": "relisted: a new clock"})
        start = clock_of(db, iid, rows, now, backfilled)
        blocked = why_not(db, it, rows)
        cut = None if stage >= len(STAGES) or start is None or blocked else start + CUT_AFTER
        # day 30 reached with no cut made (the roll-out; a cut that kept being put off): the relist is what is due —
        # a cut hours before a new listing at her full price would be pointless
        late = cut is not None and now >= start + RELIST_AFTER
        _set(db, iid, all_live_at=_iso(start), next_drop_at=_iso(None if late else cut))
        if cut is None or not (force or (not late and now >= cut)):
            continue
        if hold and not force:
            continue                                   # due, and waiting for the cycle's switch
        name = STAGES[stage]
        live = [r for r in rows if r["status"] == "posted" and r["url"] and _uncut(db, iid, r)]
        stamp = now.astimezone(timezone.utc).strftime("%y%m%d%H%M%S")     # one row per item, site and cycle
        with db.tx() as c:
            # the cycle's cut is taken in ONE statement: a second plan beside this one (the CLI's, the poster's) finds
            # the stage moved and adds nothing
            took = c.execute("UPDATE items SET drop_stage=?, last_drop_at=?, next_drop_at=NULL, updated_at=? WHERE id=? "
                             "AND COALESCE(drop_stage, 0)=?", (stage + 1, _iso(now), _iso(_now()), iid, stage)).rowcount
            for r in live if took else ():
                c.execute("INSERT OR IGNORE INTO price_changes (id, item_id, marketplace, stage, status, due_at, "
                          "created_at, updated_at) VALUES (?,?,?,?,'pending',?,?,?)",
                          (f"pc_{iid}_{r['marketplace']}_{name}_{stamp}", iid, r["marketplace"], name, _iso(cut),
                           _iso(now), _iso(now)))
        if not (took and live):
            continue
        db.log(iid, "price_drop_due", {"stage": name, "sites": [r["marketplace"] for r in live], "forced": force})
        started.append(f"{iid}:{name}")
    return started


OWNER = "owner"                           # WO45 follow-up: the owner's own price for a live item ("price 80")


def owner_price(db: DB, iid: str, amount: int) -> list[str]:
    """WO45 follow-up (the owner): a reply "price 80" to a live item's card changes its price on every site it is on,
    through the WO41 price-edit path — one row per live site, stage `owner`, the new price given (the site's price
    is read right before the change as always; the floor and the automatic stages don't apply); the item's
    `owner_price` and each listing's `price` follow once the site shows it. Open automatic drops of the item are
    called off (her price wins). Returns the rows made."""
    it = db.item(iid)
    if it is None:
        raise ValueError(f"unknown item {iid}")
    if it["status"] != "posted":
        raise ValueError(f"the item is {it['status']}: a price before it is listed goes on its card")
    live = [r for r in db.listings_for(iid) if r["status"] == "posted" and r["url"]]
    if not live:
        raise ValueError("the item isn't live on any site")
    cancel(db, iid, "the owner's own price")
    now, rows = _now(), []
    stamp = now.strftime("%y%m%d%H%M%S")
    with db.tx() as c:
        for r in live:
            rid = f"pc_{iid}_{r['marketplace']}_{OWNER}_{stamp}"
            # WO57 §3: her price is the base on all four sites — eBay's own price is worked out from it (the same
            # profit as on Poshmark), never typed
            new = float(ebay_prices.for_base(r, amount)) if r["marketplace"] == "ebay" else float(amount)
            c.execute("INSERT OR IGNORE INTO price_changes (id, item_id, marketplace, stage, new_price, status, due_at, "
                      "created_at, updated_at) VALUES (?,?,?,?,?,'pending',?,?,?)",
                      (rid, iid, r["marketplace"], OWNER, new, _iso(now), _iso(now), _iso(now)))
            rows.append(rid)
        c.execute("UPDATE items SET owner_price=?, updated_at=? WHERE id=?", (int(amount), _iso(_now()), iid))
    db.log(iid, "owner_price_change", {"amount": amount, "sites": [r["marketplace"] for r in live]})
    return rows


def _owner_done(db: DB, iid: str) -> None:
    """ONE private line once every site's owner-price row of the item is settled."""
    rows = db.conn.execute("SELECT * FROM price_changes WHERE item_id=? AND stage=? AND dry=0 ORDER BY created_at DESC",
                           (iid, OWNER)).fetchall()
    newest = rows[0]["created_at"] if rows else None
    mine = [r for r in rows if r["created_at"] == newest]
    if not mine or any(r["status"] in OPEN for r in mine) or any(r["announced_at"] for r in mine):
        return
    it = db.item(iid)
    hers = float(it["owner_price"]) if it is not None and it["owner_price"] else mine[0]["new_price"]

    def named(r) -> str:          # WO57: a site whose own price differs (eBay's, worked out from hers) says it
        label = crosslist.LABEL.get(r["marketplace"], r["marketplace"])
        return label if r["new_price"] is None or float(r["new_price"]) == float(hers) else f"{label} ${r['new_price']:g}"
    done = [named(r) for r in mine if r["status"] == "done"]
    missed = [f"{crosslist.LABEL.get(r['marketplace'], r['marketplace'])} ({r['error'] or r['status']})"
              for r in mine if r["status"] != "done"]
    new = hers
    text = f"✓ {short_name(db, iid)}: ${new:g} on {', '.join(done)}" if done else f"⚠️ {short_name(db, iid)}: ${new:g}"
    if missed:
        text += (" — not on " if done else " not changed on ") + ", ".join(missed)
    notify.say(text)
    with db.tx() as c:
        c.executemany("UPDATE price_changes SET announced_at=? WHERE id=?", [(_iso(_now()), r["id"]) for r in mine])


def _set(db: DB, iid: str, **values) -> None:
    it = db.item(iid)
    if it is not None and any(it[k] != v for k, v in values.items()):
        db.set_item(iid, **values)                   # updated_at too: the API takes only a newer record


def dry_rows(db: DB, iid: str) -> list[str]:
    """`thrift price-drop --dry-run <item>`: a dry run on each live site — the edit page filled with the price a cut
    would give, never saved, screenshots kept. Done by the running poster."""
    it = db.item(iid)
    if it is None:
        raise ValueError(f"unknown item {iid}")
    stamp = _iso(_now())
    out = []
    for r in db.listings_for(iid):
        if r["status"] == "posted" and r["url"]:
            rid = f"pcdry_{iid}_{r['marketplace']}_{_now():%Y%m%d%H%M%S}"
            db.conn.execute("INSERT INTO price_changes (id, item_id, marketplace, stage, status, dry, created_at, "
                            "updated_at) VALUES (?,?,?,'dry','pending',1,?,?)", (rid, iid, r["marketplace"], stamp, stamp))
            out.append(r["marketplace"])
    return out


def retry_now(db: DB, site: str, refused: str | None = None) -> list[str]:
    """`thrift price-drop --retry <site> [--refused <words>]`: the site's cuts waiting for their next try (pending,
    a failure recorded, fewer than MAX attempts) tried at the site's next idle turn instead of 6 hours later — after a
    fix (WO71: Depop's edit page refused 13 cuts for want of a gender). `refused`: only those whose failure says it.
    Nothing is saved here: the site's own worker makes each, with every check of a cut. Returns the item ids."""
    rows = db.conn.execute("SELECT * FROM price_changes WHERE marketplace=? AND status='pending' AND dry=0 AND "
                           "error IS NOT NULL AND attempts < ? AND retry_at IS NOT NULL", (site, MAX_ATTEMPTS)).fetchall()
    rows = [r for r in rows if not refused or refused.lower() in str(r["error"] or "").lower()]
    for r in rows:
        _update(db, r["id"], retry_at=_iso(_now()))
    db.log(None, "price_drop_retry_now", {"site": site, "items": [r["item_id"] for r in rows], "refused": refused})
    return [r["item_id"] for r in rows]


def exclude(db: DB, iid: str) -> int:
    """The owner's 'no drop': this item never drops; its open drops are called off. Returns how many. (Its 30-day
    relist goes on: `relist_due`.)"""
    db.set_item(iid, no_drop=_iso(_now()), next_drop_at=None)
    return cancel(db, iid, NO_DROP_SAID)


def cancel(db: DB, iid: str, why: str) -> int:
    """The item's open drops called off (sold, excluded): never saved after this."""
    cur = db.conn.execute(f"UPDATE price_changes SET status='skipped', error=?, updated_at=? WHERE item_id=? AND "
                          f"status IN ({','.join('?' * len(OPEN))})", (why, _iso(_now()), iid, *OPEN))
    if cur.rowcount:
        db.log(iid, "price_drop_cancelled", {"why": why, "rows": cur.rowcount})
    return cur.rowcount


# ---------------------------------------------------------------- one site's next drop

def due_rows(db: DB, site: str, now: datetime | None = None) -> list:
    now = now or _now()
    rows = db.conn.execute(f"SELECT * FROM price_changes WHERE marketplace=? AND status IN ({','.join('?' * len(OPEN))}) "
                           "ORDER BY dry DESC, created_at", (site, *OPEN)).fetchall()
    return [r for r in rows if (_t(r["retry_at"]) or now) <= now]


def may_drop(s: Settings, db: DB, site: str, dry: bool) -> bool:
    """The poster LIVE (any hour: WO54 §3), never with PAUSE, the lid closed or the site stopped for the window."""
    from thrift_agent import power
    from thrift_agent.post import runner
    from thrift_agent.scheduler import can_post
    if dry or not s.get("price_drop.enabled", True) or s.flag_set("PAUSE") or runner._paused(db):
        return False
    if power.lid_closed() is True or crosslist.blocked(db, site):
        return False
    return can_post(s, 0, 0)[0]


async def run_one(s: Settings, db: DB, site: str, poster, ctx, sites: list[str] | None = None,
                  dry: bool = False) -> bool:
    """The site's next due drop (or the owner's dry run), if any. True when it worked on one."""
    if not may_drop(s, db, site, dry):
        return False
    rows = due_rows(db, site)
    if not rows:
        return False
    await apply(s, db, rows[0], poster, ctx, sites or [site])
    return True


def _update(db: DB, rid: str, **values) -> None:
    values["updated_at"] = _iso(_now())
    db.conn.execute(f"UPDATE price_changes SET {', '.join(f'{k}=?' for k in values)} WHERE id=?", (*values.values(), rid))


def _done(db: DB, row, new: float, note: str, stage: str | None = None) -> None:
    old = row["old_price"]
    pct = round(100 * (1 - new / old), 1) if old else None
    _update(db, row["id"], status="done", new_price=new, pct=pct, done_at=_iso(_now()), error=None, evidence=note,
            **({"stage": stage} if stage else {}))
    db.upsert_listing(row["item_id"], row["marketplace"], price_live=new, price_read_at=_iso(_now()),
                      **({"price": int(round(new))} if row["stage"] == OWNER else {}))   # her price is the listing's
    if row["marketplace"] == "ebay" and not row["dry"] and "by hand" not in (note or ""):
        # WO57: the base the eBay price now stands for — her new price, or the old base after its own 10% drop
        it = db.item(row["item_id"])
        was = ebay_prices.base_of(db.listing(row["item_id"], "ebay"))
        base = (int(it["owner_price"]) if it is not None and it["owner_price"] else None) if row["stage"] == OWNER \
            else (dropped(was) if was else None)
        ebay_prices.record(db, row["item_id"], base=base, price=new)
    db.log(row["item_id"], "price_dropped", {"mp": row["marketplace"], "stage": stage or row["stage"], "old": old,
                                             "new": new, "note": note})
    if row["stage"] == OWNER:
        _owner_done(db, row["item_id"])


def _skip(db: DB, row, why: str) -> None:
    _update(db, row["id"], status="skipped", error=why)
    db.log(row["item_id"], "price_drop_skipped", {"mp": row["marketplace"], "stage": row["stage"], "why": why})
    if row["stage"] == OWNER:
        _owner_done(db, row["item_id"])


def _failed(db: DB, row, why: str, title: str) -> None:
    attempts = int(row["attempts"] or 0) + 1
    final = attempts >= MAX_ATTEMPTS
    _update(db, row["id"], attempts=attempts, error=why[:500], status="failed" if final else "pending",
            retry_at=None if final else _iso(_now() + RETRY_AFTER))
    db.log(row["item_id"], "price_drop_failed", {"mp": row["marketplace"], "stage": row["stage"], "why": why[:300],
                                                 "attempts": attempts})
    if final and row["stage"] == OWNER:
        _owner_done(db, row["item_id"])                    # the item's one line names the site that didn't take it
    elif final:
        old, new = row["old_price"], row["new_price"]
        prices = f": ${old:g} → ${new:g}" if old and new else ""
        notify.say(f"Price drop on {crosslist.LABEL.get(row['marketplace'], row['marketplace'])} failed for {title}"
                   f"{prices}. Please change it by hand.")


def _read_line(db: DB, row, read: dict) -> None:
    if read.get("price") is not None:
        db.upsert_listing(row["item_id"], row["marketplace"], price_live=read["price"], price_read_at=_iso(_now()))


async def apply(s: Settings, db: DB, row, poster, ctx, sites: list[str]) -> str:
    """One row: the site's live price read, the new price worked out, the edit page filled and saved ONCE, the site's
    data read until it shows the new price. Returns the row's new status."""
    from thrift_agent import sales
    iid, site = row["item_id"], row["marketplace"]
    it = db.item(iid)
    title = crosslist.item_name(db, iid) if it is not None else iid
    listing = db.listing(iid, site)
    dry = bool(row["dry"])
    owner = row["stage"] == OWNER                       # her own price: no floor, no 'no drop', no hand-change rule
    stops = not_for_sale if owner else why_not          # … so her 'no drop' stops a cut, never her own price
    if why := (stops(db, it) if not dry else None):
        _skip(db, row, why)
        return "skipped"
    if listing is None or listing["status"] != "posted" or not listing["url"]:
        _skip(db, row, "not live on this site")
        return "skipped"
    # WO71: a cut planned for a listing that was deleted and posted again since (the 30-day relist) is never made on
    # the new listing — its own cut comes with its own cycle, 14 days after it
    posted, made = _t(listing["posted_at"]), _t(row["created_at"])
    if row["stage"] in CUTS and posted and made and posted > made:
        _skip(db, row, "the listing was posted again after this cut was planned")
        return "skipped"
    url = listing["url"]
    from thrift_agent.post.base import AccountBlocked
    try:
        read = await poster.read_price(ctx, url)
    except AccountBlocked:
        raise                                       # a login / CAPTCHA page: the site stops for the window
    except Exception as e:  # noqa: BLE001 — nothing was changed
        read = {"error": f"{type(e).__name__}: {e}"}
    _read_line(db, row, read)
    live = read.get("price")
    if read.get("error") or live is None:
        if row["status"] in ("saving", "unconfirmed"):     # saved before: never a second Save without a read
            _update(db, row["id"], status="unconfirmed", retry_at=_iso(_now() + RECHECK_AFTER),
                    attempts=int(row["attempts"] or 0) + 1)
            if int(row["attempts"] or 0) + 1 >= MAX_ATTEMPTS:
                _failed(db, db.conn.execute("SELECT * FROM price_changes WHERE id=?", (row["id"],)).fetchone(),
                        "saved, but the site's price couldn't be read", title)
            return "unconfirmed"
        _failed(db, row, f"couldn't read the price: {read.get('error') or 'no price shown'}", title)
        return "pending"
    if read.get("unavailable"):
        _skip(db, row, f"not for sale on the site ({read['unavailable']})")
        return "skipped"
    old = row["old_price"]
    if row["status"] in ("saving", "unconfirmed"):
        if row["new_price"] is not None and live == row["new_price"]:
            _done(db, row, live, "the site's data shows the new price")
            return "done"
        if old is not None and live < old and not owner:
            _done(db, row, live, f"changed by hand to ${live:g}", stage=None)
            return "done"
        # the old price still: the Save didn't take — one attempt counted, tried again the next window
        _failed(db, _fresh(db, row["id"]), "saved, but the site still shows the old price", title)
        return _fresh(db, row["id"])["status"]
    if owner and row["new_price"] is not None and float(live) == float(row["new_price"]):
        _done(db, row, live, "the site shows that price already")
        return "done"
    if old is not None and live < old and not dry and not owner:
        _done(db, row, live, f"changed by hand to ${live:g}")
        return "done"
    old = live
    if owner:
        new = float(row["new_price"])
    elif row["new_price"] is not None and row["old_price"] == live:
        new = row["new_price"]
    elif site == "ebay":          # WO57 §5: recomputed from the new base (the same profit as Poshmark's new price)
        new = ebay_prices.after_drop(listing, live, dropped)[0]
    else:
        new = dropped(live)
    if (low := too_low(site, new, None if owner else floor_of(s))) and not dry:
        _update(db, row["id"], old_price=old, new_price=new)
        _skip(db, row, low)
        return "skipped"
    _update(db, row["id"], old_price=old, new_price=new, pct=round(100 * (1 - new / old), 1) if old else None)
    row = _fresh(db, row["id"])

    def go() -> bool:
        """Right before the one Save: a sale that arrived meanwhile stops it; else the row is 'saving'."""
        try:
            sales.fetch_tasks(db, sites, force=True)
        except Exception:  # noqa: BLE001 — the API away: our own records decide
            pass
        # WO71: the same reasons as at the row's start — her price for a 'no drop' item was let in there and stopped
        # here ("stopped before Save: the owner said no drop"), so it never reached a site
        if why := stops(db, db.item(iid)):
            _skip(db, row, f"stopped before Save: {why}")
            return False
        _update(db, row["id"], status="saving")
        return True

    shots = s.path("failed") / "shots"
    shots.mkdir(parents=True, exist_ok=True)
    try:
        out = await poster.set_price(ctx, url, old, new, dry=dry, shots=shots, go=go, fields=_fields(listing, db))
    except Exception as e:  # noqa: BLE001
        if isinstance(e, AccountBlocked):
            if _fresh(db, row["id"])["status"] == "saving":
                _update(db, row["id"], status="unconfirmed", retry_at=_iso(_now()))
            raise
        out = {"saved": _fresh(db, row["id"])["status"] == "saving", "error": f"{type(e).__name__}: {e}"}
    row = _fresh(db, row["id"])
    if row["status"] == "skipped":
        return "skipped"
    evidence = str(out.get("shot") or "")
    if dry:
        _update(db, row["id"], status="done" if out.get("ok") else "failed", done_at=_iso(_now()),
                error=out.get("error"), evidence=evidence)
        notify.say(f"Price drop dry run on {crosslist.LABEL.get(site, site)} — {title}: ${old:g} → ${new:g} "
                   + ("filled in on the edit page, not saved" if out.get("ok") else f"not filled: {out.get('error')}")
                   + (f" · {Path(evidence).name}" if evidence else ""))
        return "done"
    if out.get("mismatch") is not None:              # the edit page showed another price: read again next turn
        _update(db, row["id"], status="pending", old_price=None, new_price=None, evidence=evidence,
                error=f"the edit page showed ${out['mismatch']} — read again")
        return "pending"
    if not out.get("saved"):
        _failed(db, row, out.get("error") or "not saved", title)
        return "pending"
    after = out.get("live_price")
    if after is not None and float(after) == float(new):
        _done(db, row, new, f"saved; the site shows ${new:g}")
        _update(db, row["id"], evidence=evidence)
        return "done"
    _update(db, row["id"], status="unconfirmed", retry_at=_iso(_now() + RECHECK_AFTER), evidence=evidence,
            error=out.get("error") or f"saved; the site showed {after if after is not None else 'no price'} yet")
    return "unconfirmed"


def _fresh(db: DB, rid: str):
    return db.conn.execute("SELECT * FROM price_changes WHERE id=?", (rid,)).fetchone()


def _fields(listing, db: DB | None = None) -> dict:
    """The fields the listing was posted with (Depop's blank ones are filled from them), its item id as the SKU (the
    evidence is named by it). WO71: a Depop Kids listing posted before Depop asked for a gender (2026-11-27) gets the
    item's own — Boys / Girls when the reading is sure or hers, else Unisex (catalogs.depop.kids_gender's rule) — its
    edit page refuses a save without one."""
    from thrift_agent.db import loads
    fields = (loads(listing["fields_json"]) or {}) if listing["fields_json"] else {}
    out = {**fields, "sku": fields.get("sku") or listing["item_id"]}
    if db is not None and listing["marketplace"] == "depop" and not out.get("gender") and \
            str(out.get("category") or "").startswith("Kids"):
        out["gender"] = kids_gender_of(db, listing["item_id"])
    return out


def kids_gender_of(db: DB, iid: str) -> str:
    """The item's gender as Depop's Kids form takes it: "Girls" / "Boys" when her answer or a sure reading says so,
    else "Unisex"."""
    from thrift_agent.catalogs.depop import KIDS_SURE
    from thrift_agent.db import loads
    it = db.item(iid)
    if it is None:
        return "Unisex"
    if "owner_kids_gender" in it.keys() and it["owner_kids_gender"]:
        said, sure = str(it["owner_kids_gender"]), 1.0
    else:
        facts = (loads(it["facts"]) or {}) if it["facts"] else {}
        said, sure = str(facts.get("kids_gender") or ""), float(facts.get("kids_gender_confidence") or 0)
    return {"girls": "Girls", "boys": "Boys"}.get(said.lower(), "Unisex") if sure >= KIDS_SURE else "Unisex"


# ---------------------------------------------------------------- the group's line, once a day

def _today(s: Settings) -> str:
    tz = s.get("schedule.timezone") or "America/New_York"
    return datetime.now(ZoneInfo(tz)).date().isoformat()


def short_name(db: DB, iid: str) -> str:
    """The item's name as on its group card ("Levi's 501 Cutoff Shorts"): the copy's short name, else the title cut."""
    from thrift_agent.brain import copy as copywriter
    from thrift_agent.db import loads
    from thrift_agent.schema import Facts
    it = db.item(iid)
    render = ((loads(it["renders"]) or {}).get("poshmark") or {}) if it else {}
    try:
        facts = Facts.model_validate(loads(it["facts"])) if it and it["facts"] else None
    except Exception:  # noqa: BLE001 — the title alone
        facts = None
    return copywriter.short_name(render.get("short_name"), render.get("title") or iid, facts)


def announce(s: Settings, db: DB, now: datetime | None = None) -> str | None:
    """ONE group line a day, once the day's drops are done (none still to try now); nothing on a day without drops."""
    now = now or _now()
    today = _today(s)
    if db.kv_get(SAID) == today:
        return None
    if [r for r in db.conn.execute(f"SELECT * FROM price_changes WHERE dry=0 AND status IN "
                                   f"({','.join('?' * len(OPEN))})", OPEN).fetchall()
            if (_t(r["retry_at"]) or now) <= now]:
        return None
    rows = db.conn.execute("SELECT * FROM price_changes WHERE dry=0 AND status='done' AND announced_at IS NULL "
                           "AND stage<>? ORDER BY item_id, marketplace", (OWNER,)).fetchall()   # her own: a private line
    if not rows:
        return None
    parts, seen = [], []
    order = {r["item_id"]: tuple(db.conn.execute("SELECT created_at, rowid FROM items WHERE id=?",
                                                 (r["item_id"],)).fetchone() or ("", 0)) for r in rows}
    for iid in sorted(order, key=order.get):                 # the oldest item first
        mine = [r for r in rows if r["item_id"] == iid]
        pairs = {(r["old_price"], r["new_price"]) for r in mine}
        rest = {(r["old_price"], r["new_price"]) for r in mine if r["marketplace"] != "ebay"}
        if len(pairs) == 1:
            old, new = next(iter(pairs))
            prices = f"${old:g} → ${new:g}"
        elif len(rest) == 1:      # WO57: one price on the three, eBay's own beside it
            old, new = next(iter(rest))
            e = next(r for r in mine if r["marketplace"] == "ebay")
            prices = f"${old:g} → ${new:g} (eBay ${e['old_price']:g} → ${e['new_price']:g})"
        else:
            prices = ", ".join(f"{crosslist.LABEL.get(r['marketplace'], r['marketplace'])} ${r['old_price']:g} → "
                               f"${r['new_price']:g}" for r in mine)
        parts.append(f"{short_name(db, iid)} {prices}")          # WO71: one cut a cycle — no "(last drop)" any more
        seen.extend(r["id"] for r in mine)
    text = f"🔻 Prices down {PERCENT}% today: " + " · ".join(parts) + "."
    notify.group(text)
    with db.tx() as c:
        c.executemany("UPDATE price_changes SET announced_at=? WHERE id=?", [(_iso(now), rid) for rid in seen])
    db.kv_set(SAID, today)
    db.log(None, "price_drop_said", {"text": text})
    return text


# ---------------------------------------------------------------- what is due, for the owner

def _when(t: datetime, now: datetime) -> str:
    return f"{t:%Y-%m-%d}" + (" (due now)" if t <= now else f" (in {(t - now).days} days)")


def listing_text(db: DB, now: datetime | None = None) -> list[str]:
    """`thrift price-drop --list`: each live item's clock, its cut (its date, made, or why none) and its 30-day
    relist's date (`relist_due`), the item with the soonest date first."""
    now = now or _now()
    out = []
    items = db.conn.execute("SELECT * FROM items WHERE status='posted' ORDER BY created_at, rowid").fetchall()
    for n, it in enumerate(items):                           # the oldest item first among equal dates
        rows = db.listings_for(it["id"])
        nxt, made, since = _t(it["next_drop_at"]), _t(it["last_drop_at"]), _t(it["all_live_at"])
        relist = relist_due(db, it, rows, now)
        if nxt:
            cut = f"cut {_when(nxt, now)}"
        elif int(it["drop_stage"] or 0) >= len(STAGES):
            cut = "cut made" + (f" {made:%Y-%m-%d}" if made else "")
        elif why := why_not(db, it, rows):
            cut = f"no cut: {why}"
        elif since is None:
            cut = "no cut: not live on all sites yet"
        else:
            cut = "no cut: past day 30 — the relist comes first"
        text = (f"{it['id']} {crosslist.item_name(db, it['id'])}"
                + (f" — live on all since {since:%Y-%m-%d}" if since else "") + f" — {cut}"
                + (f" · relist {_when(relist, now)}" if relist else ""))
        soonest = min((t for t in (nxt, relist) if t), default=None)
        out.append((soonest is None, soonest or now, n, text))
    return [text for *_, text in sorted(out)]
