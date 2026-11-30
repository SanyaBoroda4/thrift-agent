"""The every-site check (the owner, 2026-11-27 — report 82): for every active item that isn't sold, the sites it
should be on against where it is REALLY live, by each site's OWN data, not our records.

The sites' own data:
- Poshmark: each recorded listing's public page (`crosslist.poshmark_listing`: for sale / sold / not for sale / 404) —
  the same plain GET the photo check makes; that GET is also the link's own check (it opens the card's address).
- Depop, Vinted, eBay: the shop's own list, read in bulk by the running poster (Depop's products JSON, Vinted's
  wardrobe JSON, eBay's Listing API) and kept beside the DB by `photocheck.save_shop` (<var>/shops/<site>.json);
  `ask()` has the poster read all three again within its next photo check (≤ 5 min).

`check()` is pure: the rows, the shops and Poshmark's readings in, the table out. `apply()` acts on it: a failed row
back in line (never one a site already holds: a listing found there but not recorded is reported, never posted over),
each item's ✅ card edited in place when its text changed (never a second card; an item that never had one gets it),
and the one private line. Nothing here clicks anything on a site.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from thrift_agent import crosslist
from thrift_agent.config import Settings
from thrift_agent.db import DB, listing_id_from, loads

SITES = ("poshmark", "depop", "vinted", "ebay")
SHOP_SITES = ("depop", "vinted", "ebay")
SHOP_MAX_AGE = timedelta(hours=6)        # a shop's list older than this proves nothing about now
POSH_PACE = 1.0                          # seconds between Poshmark's public pages (the photo check's own request)
CARD_PACE = 3.2                          # seconds between card edits (Telegram: about 20 messages a minute in a group)
GONE = "gone from "                      # photocheck.GONE_PREFIX: a row its site no longer has (WO56: never relisted)


def shops_dir(s: Settings) -> Path:
    return s.path("db").parent / "shops"


def _when(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def load_shop(s: Settings, mp: str, now: datetime | None = None) -> dict:
    """The shop's own list as the poster last read it: {"at", "complete", "fresh", "n", "by_key": {id / slug / sku:
    record}} — {"fresh": False, "why"} when there is none or it is older than SHOP_MAX_AGE."""
    now = now or datetime.now(timezone.utc)
    p = shops_dir(s) / f"{mp}.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"fresh": False, "why": "its shop wasn't read yet", "by_key": {}, "listings": []}
    at = _when(data.get("at"))
    listings = [x for x in data.get("listings") or [] if isinstance(x, dict)]
    by_key: dict[str, dict] = {}
    for rec in listings:
        for key in (rec.get("id"), rec.get("slug"), listing_id_from(mp, rec.get("url"))):
            if key:
                by_key[str(key)] = rec
    out = {"at": at, "complete": bool(data.get("complete")), "n": len(listings), "by_key": by_key,
           "listings": listings, "source": data.get("source"), "fresh": at is not None and now - at <= SHOP_MAX_AGE}
    if not out["fresh"]:
        out["why"] = "its shop wasn't read in the last 6 hours"
    return out


def active_items(db: DB) -> list[str]:
    """Every item for sale: live on at least one site by our records, sold on none, never a test item, the canary or
    a dropped twin — nor an import of hers not let in yet (WO73: only her own Poshmark listing, its turn to come). The
    oldest listing first."""
    out = []
    for r in db.conn.execute(
            "SELECT l.item_id, MIN(COALESCE(l.posted_at, l.updated_at)) AS first FROM listings l JOIN items i ON "
            "i.id = l.item_id WHERE COALESCE(i.test, 0) = 0 AND i.status NOT IN ('canary', 'dropped', 'imported') "
            "GROUP BY l.item_id ORDER BY first, l.item_id").fetchall():
        rows = db.listings_for(r["item_id"])
        if any(x["status"] == "posted" for x in rows) and not any(x["status"] == "sold" for x in rows):
            out.append(r["item_id"])
    return out


def _clock(t: datetime | None) -> str:
    return t.astimezone().strftime("%I:%M %p").lstrip("0") if t else "?"


def shop_state(mp: str, row, shop: dict) -> dict:
    """One recorded listing against its shop's own list: {"live": True | False | None, "how"}."""
    site = crosslist.LABEL.get(mp, mp)
    if not shop.get("fresh"):
        return {"live": None, "how": f"{site}: {shop.get('why') or 'no reading'}"}
    key = listing_id_from(mp, row["url"]) or row["listing_id"]
    rec = shop["by_key"].get(str(key)) if key else None
    read = f"{site}'s own list, read {_clock(shop['at'])} ({shop['n']} listings)"
    if rec is None:
        if not shop.get("complete"):
            return {"live": None, "how": f"not in {read} — but that read didn't reach the shop's end"}
        return {"live": False, "how": f"not in {read}"}
    if rec.get("sold") or rec.get("is_closed"):
        return {"live": False, "how": f"{site} shows it sold / closed ({read})"}
    if rec.get("is_hidden") or rec.get("is_draft"):
        return {"live": False, "how": f"{site} shows it hidden ({read})"}
    return {"live": True, "how": read, "price": rec.get("price")}


def posh_state(reading: dict | None) -> dict:
    """Poshmark's public page for the listing (`crosslist.poshmark_listing`): for sale or not."""
    if not reading:
        return {"live": None, "how": "Poshmark's page couldn't be read"}
    if reading.get("for_sale") is False:
        return {"live": False, "how": f"Poshmark's own page shows it {reading.get('status') or 'not for sale'}"}
    return {"live": True, "how": "Poshmark's own page: for sale", "price": reading.get("price")}


def should(s: Settings | None, db: DB, iid: str, mp: str, row, since: str | None = None) -> tuple[bool, str]:
    """(should this item be on this site now, why / why not) — for a row that isn't `posted`."""
    from thrift_agent import sales
    site = crosslist.LABEL.get(mp, mp)
    if s is not None and mp != "poshmark" and mp not in crosslist.enabled(s):
        return False, f"{site} is off"
    if row is None:
        if mp != "ebay":
            return True, "no row"
        from thrift_agent.ebay import backfill
        since = since or backfill.since_of(s)
        first = db.conn.execute("SELECT MIN(posted_at) FROM listings WHERE item_id=? AND posted_at IS NOT NULL",
                                (iid,)).fetchone()[0]
        if first and str(first)[:10] < since:
            return False, f"first posted {str(first)[:10]}, before the eBay backfill's start ({since})"
        return True, "not let in by the eBay backfill yet"
    error = row["error"] or ""
    if row["status"] == "delisted":
        return (False, "the site no longer has it (deleted by her, or removed by the site) — never relisted by "
                       "itself") if error.startswith(GONE) else (False, "taken down")
    if row["status"] == "skipped":
        kept = next((k for k in sales.KEEP_REASONS if k in error), None)
        return (False, f"left out: {error[:80]}") if kept else (True, f"skipped: {error[:80]}")
    if row["status"] in ("queued", "posting"):
        return True, "in line" + (f" ({error[:60]})" if error else "")
    if row["status"] == "failed":
        return True, ("being verified by the site's own data" if error.startswith("unconfirmed publish")
                      else f"failed: {error[:80]}")
    return True, row["status"]


def unrecorded(mp: str, iid: str, title: str | None, shop: dict) -> dict | None:
    """A live listing of this item in the shop's own list that our records don't hold: eBay by its SKU (our item id),
    Vinted by the exact title, Depop by its address's words. Reported, never recorded or posted over from here."""
    from thrift_agent.post.ext_driver import same_title, slug_matches
    if not shop.get("fresh"):
        return None
    for rec in shop.get("listings") or []:
        if rec.get("sold") or rec.get("is_closed") or rec.get("is_hidden") or rec.get("is_draft"):
            continue
        if mp == "ebay" and str(rec.get("sku") or "").split("-r")[0] == iid:
            return rec
        if mp == "vinted" and title and same_title(rec.get("title"), title):
            return rec
        if mp == "depop" and title and rec.get("url") and slug_matches(rec["url"], title):
            return rec
    return None


def strangers(db: DB, mp: str, shop: dict) -> int | None:
    """How many live listings of the shop's own list no row of ours holds (any item, any status): her hand-made
    listings and anything older than the agent — counted, never touched. None without a fresh list."""
    if not shop.get("fresh"):
        return None
    ours = set()
    for r in db.conn.execute("SELECT url, listing_id FROM listings WHERE marketplace=?", (mp,)):
        for key in (listing_id_from(mp, r["url"]), r["listing_id"]):
            if key:
                ours.add(str(key))
    n = 0
    for rec in shop.get("listings") or []:
        if rec.get("sold") or rec.get("is_closed") or rec.get("is_hidden") or rec.get("is_draft"):
            continue
        keys = {str(k) for k in (rec.get("id"), rec.get("slug"), listing_id_from(mp, rec.get("url"))) if k}
        n += not (keys & ours)
    return n


def check(s: Settings | None, db: DB, shops: dict, posh: dict, items: list[str] | None = None) -> dict:
    """The table: {"items": {item: {"title", "sites": {site: {"row", "url", "live", "how", "should", "why",
    "found"}}}}, "live": {site: n}, "waiting": [(item, site, why)], "doubt": [(item, site, how)], "n"}.
    `shops`: {site: load_shop()}, `posh`: {item: crosslist.poshmark_listing()'s reading}."""
    out: dict = {"items": {}, "live": {mp: 0 for mp in SITES}, "waiting": [], "doubt": [], "left": []}
    for iid in items if items is not None else active_items(db):
        it = db.item(iid)
        title = ((loads(it["renders"]) or {}).get("poshmark") or {}).get("title") if it and it["renders"] else None
        rows = {r["marketplace"]: r for r in db.listings_for(iid)}
        entry = {"title": title or iid, "sites": {}}
        for mp in SITES:
            row = rows.get(mp)
            cell = {"row": row["status"] if row is not None else None, "url": row["url"] if row is not None else None}
            if row is not None and row["status"] == "posted" and row["url"]:
                cell.update(posh_state(posh.get(iid)) if mp == "poshmark" else shop_state(mp, row, shops.get(mp) or {}))
                cell["should"] = True
                if cell["live"] is True:
                    out["live"][mp] += 1
                else:                                  # our record says live; the site's own data doesn't (or can't say)
                    out["doubt"].append((iid, mp, cell["how"]))
            else:
                cell["live"] = False
                cell["should"], cell["why"] = should(s, db, iid, mp, row)
                found = unrecorded(mp, iid, title, shops.get(mp) or {}) if mp != "poshmark" and cell["should"] else None
                if found is not None:
                    cell["found"] = found.get("url") or found.get("id")
                    cell["why"] = f"found on {crosslist.LABEL[mp]} but not recorded ({cell['found']}) — not posted again"
                if cell["should"]:
                    out["waiting"].append((iid, mp, cell["why"]))
                else:                                  # not meant to be there now: said, never counted as waiting
                    out["left"].append((iid, mp, cell["why"]))
            entry["sites"][mp] = cell
        out["items"][iid] = entry
    out["n"] = len(out["items"])
    return out


def read_poshmark(db: DB, items: list[str], pace: float = POSH_PACE, get=None, sleep=None) -> dict:
    """Poshmark's public page of every recorded live listing, one GET each (paced): {item: reading or None}."""
    get = get or crosslist.poshmark_listing
    out = {}
    for n, iid in enumerate(items):
        row = db.listing(iid, "poshmark")
        if row is None or row["status"] != "posted" or not row["url"]:
            continue
        if n and pace > 0:
            (sleep or time.sleep)(pace)
        try:
            out[iid] = get(row["url"])
        except Exception:  # noqa: BLE001 — unreadable is "couldn't be read", never "gone"
            out[iid] = None
    return out


def ask(db: DB) -> None:
    """The running poster reads the three shops again at its next photo check (within 5 minutes; read only)."""
    from thrift_agent import photocheck
    for mp in SHOP_SITES:
        photocheck.ask_bulk(db, mp)


def cards(s: Settings, db: DB, table: dict) -> dict:
    """Each active item's ✅ card against what it should say now: {"stale": [items whose text would change],
    "none": [items that never had a card], "dead": [(item, site, url, how)] — a link on the card whose listing the
    site's own data doesn't show live}."""
    out = {"stale": [], "none": [], "dead": []}
    for iid, entry in table["items"].items():
        row = crosslist.card_row(db, iid)
        if row is None:
            out["none"].append(iid)
        else:
            try:
                if crosslist._body(crosslist.card_text(s, db, iid)) != crosslist._body(row["text"]):
                    out["stale"].append(iid)
            except Exception as e:  # noqa: BLE001 — a card that can't be drawn is reported, never guessed
                out["dead"].append((iid, "card", None, f"can't be drawn: {type(e).__name__}"))
        for mp, cell in entry["sites"].items():
            if cell["row"] == "posted" and cell["url"] and cell["live"] is False:
                out["dead"].append((iid, mp, cell["url"], cell["how"]))
    return out


def apply(s: Settings, db: DB, table: dict, pace: float = CARD_PACE, sleep=None) -> dict:
    """Act on the table: a failed / skipped row that should be up and isn't found on its site goes back in line
    (`pipeline.requeue`: only a row that never reached the site); every stale card edited in place; an item that
    never had a card gets its one card. Returns {"requeued", "kept", "edited", "sent"}."""
    from thrift_agent import pipeline
    wait = sleep or time.sleep
    done = {"requeued": [], "kept": [], "edited": [], "sent": []}
    for iid, entry in table["items"].items():
        for mp, cell in entry["sites"].items():
            if not cell.get("should") or cell["row"] not in ("failed", "skipped") or cell.get("found"):
                continue
            try:
                pipeline.requeue(s, db, iid, mp)
                done["requeued"].append((iid, mp))
                db.log(iid, "everysite_requeued", {"mp": mp, "why": cell.get("why")})
            except ValueError as e:
                done["kept"].append((iid, mp, str(e)[:120]))
    state = cards(s, db, table)
    n = 0
    for iid in state["stale"]:
        if n and pace > 0:
            wait(pace)
        before = (crosslist.card_row(db, iid) or {"text": ""})["text"]
        crosslist.refresh_card(s, db, iid)
        after = (crosslist.card_row(db, iid) or {"text": ""})["text"]
        if after != before:
            done["edited"].append(iid)
            n += 1
    for iid in state["none"]:
        if n and pace > 0:
            wait(pace)
        if _first_card(s, db, iid):
            done["sent"].append(iid)
            n += 1
    db.log(None, "everysite", {"items": table["n"], "live": table["live"], "waiting": len(table["waiting"]),
                               "doubt": len(table["doubt"]), "requeued": len(done["requeued"]),
                               "edited": len(done["edited"]), "sent": len(done["sent"])})
    return done


def _first_card(s: Settings, db: DB, iid: str) -> bool:
    """The one card of an item that never had one: as `announce` sends it; an item announced before the cards existed
    (WO34's one-line message) gets its card too — once, the outbox row decides."""
    if crosslist.card_row(db, iid) is not None:
        return False
    if crosslist.announce(s, db, iid) is not None and crosslist.card_row(db, iid) is not None:
        return True
    if crosslist.card_row(db, iid) is not None:
        return False
    try:
        sent = crosslist._card(s, db, iid, crosslist.card_text(s, db, iid), edit=False)
    except RuntimeError as e:
        db.log(iid, "card_not_sent", {"error": str(e)[:200]})
        return False
    if sent:
        db.log(iid, "posted_announced", {"mps": [r["marketplace"] for r in db.listings_for(iid)
                                                 if r["status"] == "posted"], "to": "card (every-site check)"})
    return bool(sent)


def reasons(table: dict) -> str:
    """Why the waiting ones wait, shortest first: "Depop 9 in line · eBay 2 failed"."""
    groups: dict[str, int] = {}
    for _iid, mp, why in table["waiting"]:
        word = ("found there but not recorded" if "not recorded" in why else "in line" if why.startswith("in line")
                else "being verified" if "verified" in why else "failed, tried again by itself"
                if why.startswith("failed") else "skipped" if why.startswith("skipped") else why[:40])
        key = f"{crosslist.LABEL.get(mp, mp)}: {word}"
        groups[key] = groups.get(key, 0) + 1
    return " · ".join(f"{k} {v}" if v > 1 else k for k, v in sorted(groups.items()))


def line(table: dict, done: dict | None = None) -> str:
    """The one private line: "All N items: Poshmark N · Depop N · Vinted N · eBay N live; M cards updated; K still
    waiting (why)"."""
    live = " · ".join(f"{crosslist.LABEL[mp]} {table['live'][mp]}" for mp in SITES)
    edited = len((done or {}).get("edited") or []) + len((done or {}).get("sent") or [])
    k = len(table["waiting"]) + len(table["doubt"])
    why = reasons(table)
    if table["doubt"]:
        why = (why + " · " if why else "") + f"{len(table['doubt'])} our records call live but the site's own data " \
                                             "doesn't show (the photo check settles each)"
    return (f"All {table['n']} items: {live} live; {edited} cards updated; {k} still waiting"
            + (f" ({why})" if k else "") + "." + left_words(table))


def left_words(table: dict) -> str:
    """What is deliberately not on a site, after the line: " Left as they are: 3 listings their site no longer has
    (deleted by you, or removed by it) · 10 items shared before the eBay backfill's start." — "" when there is none."""
    gone = sum(1 for _i, _mp, why in table.get("left") or [] if "no longer has it" in why)
    early = sum(1 for _i, _mp, why in table.get("left") or [] if "before the eBay backfill" in why)
    other = len(table.get("left") or []) - gone - early
    parts = ([f"{gone} listing{'s' if gone != 1 else ''} {'their' if gone != 1 else 'its'} site no longer has "
              "(deleted by you, or removed by it)"] if gone else []) + \
            ([f"{early} item{'s' if early != 1 else ''} shared before the eBay backfill's start"] if early else []) + \
            ([f"{other} left out for a rule of its site"] if other else [])
    return (" Left as they are: " + " · ".join(parts) + ".") if parts else ""
