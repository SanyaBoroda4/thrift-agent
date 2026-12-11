"""WO73 — her own Poshmark listings, made by hand before the agent, go up on Depop, Vinted and eBay, and from then on
are the agent's like any other item (the owner, 2026-11-29: "she wants all active listings on Poshmark that were done
by herself before the agent to list on the other 3 platforms"; his decision: they are treated like the agent's own —
the take-downs on a sale, the 9 PM list, the order reads, the day-14 cut and the day-30 relist, her edits the truth).

1. **The inventory** (`inventory`, read only): her closet's public page read to its end by Poshmark's own paging
   (`read_closet`: `?sort_by=added_desc&max_id=<next_max_id>` until a page names no next one — live 2026-11-29: 3
   pages, 137 listings, its `more.total` 137), every AVAILABLE listing no record of ours holds (`ours_ids`) — sold,
   reserved, Not For Sale and drafts are not in the closet's available index and are left out again by their own
   inventory status — each read on its own public page (`listing_record`: title, description, brand, category, size,
   condition, colours, price, original price, the day she listed it, likes, every photo at its largest).
2. **Duplicates** (`find_duplicates`): her hand-made listings on Vinted, Depop and eBay (the bulk reads' shop files,
   `<var>/shops/<site>.json`, and eBay's Listing API) compared with each import by title AND by photo (a perceptual
   hash of her other listing's cover against every photo of the Poshmark one) — never by title alone. Sure (the same
   photo) → no second listing there: on Vinted her listing BECOMES this item's (`ADOPT`: its take-down, cut and relist
   work by its address and title); on Depop and eBay a listing whose SKU isn't one of our item ids can't be ended or
   relisted by the agent (their take-downs check the SKU), so that site is left out and the plan names it. Doubtful
   (a title that matches without the photo, or photos close but not the same) → never posted there, named in the plan.
3. **Each one becomes an item** (`make_item`): her photos downloaded in her order (her cover first) into a work folder
   like a share's; her price is her own price (`owner_price`), her brand, category, size and condition are her answers
   (`owner_*`), her listing's text the seller note; her Poshmark listing is the item's Poshmark row (`posted`, its
   address and id, the day she listed it), and its title / description / brand are recorded as earlier values of ours
   (`items.hand_edits` "was") — a site still showing them is our edit not landed yet, never a new hand edit of hers.
   The worker processes it like any item (the extraction, the cover check, the labels, the copy, the shop-window
   title) in a lane of its own (approve.queue: never in front of her cards); `processed` then keeps every fact of hers
   (`her_lines`: measurements, flaws, materials, "never worn", the retail price, bundle notes — her own words, added to
   the agent's description when it doesn't already say them) and never adds one (only her lines are added).
4. **The plan first** (`plan_messages`): the counts, the duplicates, eBay's free listings, the pace, what needs her,
   the first day's batch with each site's price, five examples of her text beside the agent's. "go" in the private
   chat starts it (`GO`); "skip <words>" keeps an item out; "keep her text" (all) / "keep her text <words>" keeps her
   wording on every site.
5. **The pace** (`let_in`, the poster's housekeeping): only after "go" and after the relist speed-up's last day
   (relistcycle.boost), never in the quiet hours; each New York day `imports.per_day` items (12: a site's 25 less 3
   for her new shares and 10 for the day's relists), and only while every site has room today; the oldest listing
   first. A site that pushes back slows the imports to half, said once (🐢). eBay within her free listings
   (`ebay_room`): an item over the month's room goes without eBay, which follows next month (it never moves the clock).
   Let in: the rows queued on its new sites (behind her new shares: crosslist.pending), the adopted ones recorded, ONE
   text edit on her Poshmark listing (title and description only — none of its three brand edits) and on an adopted
   Vinted listing (unless "keep her text"), the item `posted`.
6. **What she sees**: ONE silent ✅ card per item once it is live on its first NEW site, with every site's link, her
   Poshmark listing's too (crosslist.announce); ONE private progress line a day (`progress`); the 9 PM "Today:" line
   "· N imported" (the heartbeat's `imports`).
7. **Then like any item**: a sale anywhere takes every other listing down (her Poshmark one included: it is the row's
   address); the clock (`clock_skip`) starts when it is live on its new sites — her adopted listings' old dates never
   count — so the day-14 cut and the day-30 delete-and-relist (her Poshmark listing deleted, posted fresh at her price
   with the item's current text) come as for every item.

Nothing here presses a control on a site: the site workers do, on their own turns."""
from __future__ import annotations

import io
import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse

from thrift_agent import crosslist, notify
from thrift_agent.config import Settings
from thrift_agent.db import DB, listing_id_from, loads

POSH = "https://poshmark.com"
SITES = ("depop", "vinted", "ebay")                 # the new sites an import goes to
ADOPT = ("vinted",)                                 # a sure duplicate there becomes the item's listing (see the module)
FOUND, MADE, READY, QUEUED, LIVE, DONE, SKIPPED, LEFT = ("found", "made", "ready", "queued", "live", "done", "skipped",
                                                         "left")
WAITING = (FOUND, MADE, READY)                      # not let in yet
STATUS = "imported"                                 # the item's status between its processing and its let-in
PER_DAY = 12                                        # 25 a site, less 3 for her new shares and 10 for the day's relists
RESERVE = 3                                         # relistcycle.RESERVE: a site's daily listings kept for her shares
RELISTS_A_DAY = 10                                  # relistcycle.PER_DAY
EBAY_FREE = 250                                     # her free eBay listings a month
EBAY_MARGIN = 10                                    # kept free of the plan's count (a busy month of shares)
PACE = 1.0                                          # seconds between two of Poshmark's public pages
MAX_PAGES = 40
LINE_LATEST = (21, 30)                              # the day's progress line waits until 9:30 PM at the latest
SURE_DIST, SAME_DIST, NEAR_DIST = 6, 12, 18          # phash distances: the same photo / the same with a title / close
GO_KEY = "import_go"                                 # kv {"at", "by"} — "go" given
RELEASE_KEY = "import_released"                       # kv {"at", "by"} — imports.hold_for_release opened
PLAN_KEY = "import_plan"                             # kv {"at", "sent", "day", "batch", "ebay"} — the plan as sent
PROGRESS_KEY = "import_progress_said"                # kv: the New York day the progress line went
SLOW_KEY = "import_slowed"                           # kv {site: {"since", "why"}} — a site that pushed back
TEXT_KEPT = "keep her text"

# the table: db.SCHEMA's `imports` — one row per listing of hers (listing_id, url, item_id, state, title, price,
# listed_at, likes, data, dups, keep_text, why, late, let_in_at, live_at, done_at)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat(timespec="seconds") if t else None


def _t(value) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def _tz(s: Settings | None):
    from zoneinfo import ZoneInfo
    return ZoneInfo((s.get("schedule.timezone") if s is not None else None) or "America/New_York")


def local_day(s: Settings | None, t: datetime | None = None) -> str:
    return (t or _now()).astimezone(_tz(s)).date().isoformat()


def _money(v) -> float | None:
    try:
        if isinstance(v, dict):
            v = v.get("val")
        f = round(float(str(v).replace("$", "").replace(",", "")), 2) if v not in (None, "") else None
        return f if f else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- the records

def rows(db: DB, states: tuple[str, ...] | None = None) -> list:
    sql = "SELECT * FROM imports" + (f" WHERE state IN ({','.join('?' * len(states))})" if states else "")
    return db.conn.execute(sql + " ORDER BY COALESCE(listed_at, created_at), listing_id", states or ()).fetchall()


def row_of_item(db: DB, iid: str):
    return db.conn.execute("SELECT * FROM imports WHERE item_id=?", (iid,)).fetchone()


def is_import(db: DB, iid: str) -> bool:
    it = db.item(iid)
    return bool(it is not None and "import_of" in it.keys() and it["import_of"])


def items(db: DB) -> set[str]:
    """Every item made from one of her own listings."""
    return {r[0] for r in db.conn.execute("SELECT id FROM items WHERE import_of IS NOT NULL")}


def _set(db: DB, lid: str, **values) -> None:
    values["updated_at"] = _iso(_now())
    sets = ", ".join(f"{k}=?" for k in values)
    db.conn.execute(f"UPDATE imports SET {sets} WHERE listing_id=?",
                    (*[json.dumps(v) if isinstance(v, (dict, list)) else v for v in values.values()], lid))


def data_of(row) -> dict:
    return loads(row["data"]) or {} if row is not None and row["data"] else {}


def dups_of(row) -> dict:
    return loads(row["dups"]) or {} if row is not None and row["dups"] else {}


# ---------------------------------------------------------------- 1. the inventory

def read_closet(user: str, get=None, pace: float = PACE, sleep=time.sleep, max_pages: int = MAX_PAGES) -> dict:
    """Her closet's public page, newest first, read to its END by Poshmark's own paging: each page's
    `$_closet.listingsPostData` {"data": [...], "more": {"total", "next_max_id"}} — the next page asked with
    `&max_id=<next_max_id>` until a page names no next one. {"read", "complete", "rows", "total", "pages", "why"}:
    `complete` only when the last page said so and every listing it counts was read."""
    from thrift_agent import postcheck
    get = get or postcheck._get
    out: dict = {"read": False, "complete": False, "rows": [], "total": None, "pages": 0, "why": None}
    seen: set[str] = set()
    nxt = None
    while out["pages"] < max_pages:
        url = f"{POSH}/closet/{user}?sort_by=added_desc" + (f"&max_id={quote(str(nxt), safe='')}" if nxt else "")
        status, text, _ = get(url)
        if status != 200:
            out["why"] = "no answer" if status is None else f"HTTP {status}"
            return out
        lp = ((postcheck._state(text).get("$_closet") or {}).get("listingsPostData") or {})
        data, more = lp.get("data"), lp.get("more") if isinstance(lp.get("more"), dict) else {}
        if not isinstance(data, list):
            out["why"] = "no closet data on the page"
            return out
        out["pages"] += 1
        out["read"] = True
        if isinstance(more.get("total"), int):
            out["total"] = more["total"]
        fresh = [x for x in data if isinstance(x, dict) and x.get("id") and str(x["id"]) not in seen]
        for x in fresh:
            seen.add(str(x["id"]))
            out["rows"].append(x)
        nxt = more.get("next_max_id")
        if not nxt:
            out["complete"] = out["total"] is None or len(out["rows"]) >= out["total"]
            if not out["complete"]:
                out["why"] = f"{len(out['rows'])} of the {out['total']} listings Poshmark counts were read"
            return out
        if not fresh:
            out["why"] = f"page {out['pages']} brought no listing not seen before — stopped there"
            return out
        if pace > 0:
            sleep(pace)
    out["why"] = f"stopped at {max_pages} pages"
    return out


def ours_ids(db: DB) -> set[str]:
    """Every Poshmark listing id a record of ours holds or held: our rows (their address and id), the old listings the
    30-day relist deleted, the imports already made."""
    ids: set[str] = set()
    for r in db.conn.execute("SELECT listing_id, url FROM listings WHERE marketplace='poshmark'"):
        for v in (r["listing_id"], listing_id_from("poshmark", r["url"])):
            if v:
                ids.add(str(v))
    for r in db.conn.execute("SELECT old_listing_id, old_url FROM relist_sites WHERE marketplace='poshmark'"):
        for v in (r["old_listing_id"], listing_id_from("poshmark", r["old_url"])):
            if v:
                ids.add(str(v))
    return ids


def _photo_url(p: dict) -> str | None:
    """A Poshmark picture at its largest: `url_large` (the l_ copy), else `url`."""
    if not isinstance(p, dict):
        return None
    return p.get("url_large") or p.get("url") or None


def listing_record(d: dict, final: str | None = None) -> dict:
    """What her listing says, from Poshmark's own listing JSON (listingDetails, or a closet row when the page couldn't
    be read): id, address, title, description, brand, department / category / subcategory, size, condition (Poshmark's
    code: nwt | uln | ug | uf, or none), colours, price, original price, the day she listed it, likes, every photo —
    her cover first, then the others in her order, each once."""
    from thrift_agent import postcheck
    from thrift_agent.crosslist import _brand_of
    lid = str(d.get("id") or "")
    features = d.get("category_features") or []
    sub = features[0].get("display") if features and isinstance(features[0], dict) else None
    pics = [d.get("cover_shot"), *(d.get("pictures") or [])]
    photos, ids = [], set()
    for p in pics:
        url = _photo_url(p)
        key = (p or {}).get("id") or url
        if url and key not in ids:
            ids.add(key)
            photos.append(url)
    size_obj = d.get("size_obj") if isinstance(d.get("size_obj"), dict) else {}
    return {"id": lid, "url": postcheck.address(lid, d.get("title"), final) if lid else None,
            "title": str(d.get("title") or "").strip(), "description": str(d.get("description") or "").strip(),
            "brand": (_brand_of(d) or "").strip() or None,
            "department": (d.get("department") or {}).get("display") if isinstance(d.get("department"), dict) else None,
            "category": ((d.get("category_v2") or {}).get("display") if isinstance(d.get("category_v2"), dict)
                         else d.get("category")),
            "subcategory": sub, "size": str(d.get("size") or size_obj.get("display") or "").strip() or None,
            "condition": d.get("condition") or None,
            "colors": [c.get("name") for c in d.get("colors") or [] if isinstance(c, dict) and c.get("name")],
            "price": _money(d.get("price_amount")) or _money(d.get("price")),
            "original_price": _money(d.get("original_price_amount")) or _money(d.get("original_price")),
            # UTC, as every posted_at of ours (they are compared as text: listed_since)
            "listed_at": _iso(_t(d.get("first_published_at") or d.get("created_at"))) or None,
            "likes": int(d.get("like_count") or 0) if str(d.get("like_count") or "0").isdigit() else 0,
            "inventory": (d.get("inventory") or {}).get("status") if isinstance(d.get("inventory"), dict) else None,
            "status": d.get("status"), "photos": photos, "pictures_read": "pictures" in d}


def available(rec: dict) -> bool:
    """For sale on Poshmark now: its inventory says available (never sold, reserved, Not For Sale or a draft)."""
    return str(rec.get("inventory") or "").lower() == "available" and str(rec.get("status") or "published") in (
        "published", "")


def inventory(s: Settings, db: DB, get=None, pace: float = PACE, sleep=time.sleep, now: datetime | None = None) -> dict:
    """Her closet read to its end (read only) and every available listing no record of ours holds recorded as an
    import (`imports` row `found`, her listing's data); one that is no longer for sale and wasn't let in yet → `left`.
    The whole reading is kept beside the DB (`<var>/imports/closet-<time>.json`, private). Returns the counts."""
    from thrift_agent import postcheck
    get = get or postcheck._get
    now = now or _now()
    user = s.get("marketplaces.poshmark.username") if s is not None else None
    if not user:
        return {"read": False, "why": "no closet name (marketplaces.poshmark.username)"}
    closet = read_closet(str(user), get, pace, sleep)
    if not closet["read"] or not closet["complete"]:
        return {"read": False, "why": closet["why"] or "the closet wasn't read to its end", "pages": closet["pages"]}
    ours = ours_ids(db)
    rows_ = [x for x in closet["rows"] if str(x.get("id")) not in ours]
    found: list[dict] = []
    for x in rows_:
        rec = listing_record(x)
        if not available(rec):
            continue
        status, text, final = get(f"{POSH}/listing/{rec['id']}")
        d = (postcheck._state(text).get("$_listing_details") or {}).get("listingDetails") or {} if status == 200 \
            else {}
        if d and str(d.get("id") or rec["id"]) == rec["id"]:
            rec = listing_record(d, final)
        if available(rec):
            found.append(rec)
        if pace > 0:
            sleep(pace)
    stamp = _iso(now)
    ids = {r["id"] for r in found}
    with db.tx() as c:
        for rec in found:
            have = c.execute("SELECT state FROM imports WHERE listing_id=?", (rec["id"],)).fetchone()
            if have is None:
                c.execute("INSERT INTO imports (listing_id, url, state, title, price, listed_at, likes, data, created_at, "
                          "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (rec["id"], rec["url"], FOUND, rec["title"], rec["price"], rec["listed_at"], rec["likes"],
                           json.dumps(rec), stamp, stamp))
            elif have["state"] in (FOUND, MADE, READY):
                c.execute("UPDATE imports SET url=?, title=?, price=?, likes=?, data=?, updated_at=? WHERE listing_id=?",
                          (rec["url"], rec["title"], rec["price"], rec["likes"], json.dumps(rec), stamp, rec["id"]))
        for r in c.execute("SELECT listing_id FROM imports WHERE state IN (?,?,?)", WAITING).fetchall():
            if r["listing_id"] not in ids:
                c.execute("UPDATE imports SET state=?, why=?, updated_at=? WHERE listing_id=?",
                          (LEFT, "no longer for sale on Poshmark (sold, Not For Sale or deleted)", stamp,
                           r["listing_id"]))
    try:
        d = s.path("db").parent / "imports"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"closet-{now.strftime('%m%d-%H%M%S')}.json").write_text(json.dumps(
            {"at": stamp, "total": closet["total"], "pages": closet["pages"], "ours": len(closet["rows"]) - len(rows_),
             "hers": found}, indent=1), encoding="utf-8")
    except (OSError, KeyError, TypeError):
        pass
    db.log(None, "import_inventory", {"total": closet["total"], "pages": closet["pages"],
                                      "ours": len(closet["rows"]) - len(rows_), "hers": len(found)})
    return {"read": True, "total": closet["total"], "pages": closet["pages"], "ours": len(closet["rows"]) - len(rows_),
            "hers": len(found)}


# ---------------------------------------------------------------- 2. duplicates: her own listings elsewhere

def _phash_bytes(raw: bytes | None):
    if not raw:
        return None
    try:
        import imagehash
        from PIL import Image
        return imagehash.phash(Image.open(io.BytesIO(raw)).convert("RGB"))
    except Exception:  # noqa: BLE001 — a picture that can't be read compares with nothing
        return None


def _phash_file(path: Path):
    try:
        import imagehash
        from PIL import Image, ImageOps
        return imagehash.phash(ImageOps.exif_transpose(Image.open(path)).convert("RGB"))
    except Exception:  # noqa: BLE001
        return None


def _fetch(url: str) -> bytes | None:
    import httpx
    try:
        # WO74 §8 4: the platform's own TLS (the P-256 setting that got past CloudFront's block is gone)
        r = httpx.get(url, headers={"User-Agent": crosslist.UA}, timeout=30, follow_redirects=True)
        return r.content if r.status_code == 200 and r.content else None
    except httpx.HTTPError:
        return None


def shop_url(site: str, rec: dict) -> str | None:
    """A shop record's listing address: its own, else built from its id (Vinted's wardrobe JSON gives an id and no
    address — live 2026-11-30 12:56 AM: all 207 of its records lacked one, so her 50-odd Vinted listings were never
    compared and an import already on Vinted would have gone up there twice) or its slug (Depop) — the same form our
    own rows hold (vinted.com/items/<id>, depop.com/products/<slug>/)."""
    if rec.get("url"):
        return rec["url"]
    if site == "vinted" and str(rec.get("id") or "").isdigit():
        return f"https://www.vinted.com/items/{rec['id']}"
    if site == "depop" and rec.get("slug"):
        return f"https://www.depop.com/products/{rec['slug']}/"
    return None


def her_listings_elsewhere(s: Settings, db: DB, ebay_listings: list[dict] | None = None) -> dict[str, list[dict]]:
    """Her own listings on Vinted, Depop and eBay — those no record of ours holds: {site: [{"url", "title", "text",
    "cover", "price"}]}. Vinted / Depop from the bulk reads' shop files (photocheck.save_shop), eBay as given (the
    caller reads eBay's Listing API: her listings are the ones whose SKU isn't one of our item ids)."""
    held = {(r["marketplace"], r["url"]) for r in db.conn.execute("SELECT marketplace, url FROM listings WHERE url IS "
                                                                  "NOT NULL")}
    held_ids = {(r["marketplace"], str(r["listing_id"])) for r in db.conn.execute(
        "SELECT marketplace, listing_id FROM listings WHERE listing_id IS NOT NULL")}
    out: dict[str, list[dict]] = {}
    folder = s.path("db").parent / "shops" if s is not None else None
    for site in ("vinted", "depop"):
        try:
            shop = json.loads((folder / f"{site}.json").read_text(encoding="utf-8")) if folder else {}
        except (OSError, ValueError):
            shop = {}
        mine = []
        for x in shop.get("listings") or []:
            url, lid = shop_url(site, x), str(x.get("id") or x.get("slug") or "")
            if not url or (site, url) in held or (site, lid) in held_ids or (site, x.get("slug")) in held_ids:
                continue
            if x.get("sold") or x.get("is_closed") or x.get("is_draft"):
                continue
            text = x.get("title") or str(x.get("description") or "").split("\n", 1)[0]
            mine.append({"url": url, "title": text, "text": f"{text} {x.get('brand') or ''}".strip(),
                         "cover": x.get("cover"), "price": x.get("price"), "description": x.get("description"),
                         **({"hidden": True} if x.get("is_hidden") else {})})
        out[site] = mine
    if ebay_listings is not None:
        out["ebay"] = [x for x in ebay_listings if x.get("url") and ("ebay", x["url"]) not in held]
    return out


def _score(rec: dict, theirs: dict) -> float:
    from thrift_agent import handlisted
    return handlisted.score({"brand": rec.get("brand"), "title": rec.get("title"), "size": rec.get("size"),
                             "price": rec.get("price")}, theirs.get("text") or theirs.get("title") or "",
                            theirs.get("url") or "")


def judge(score: float, dist: int | None) -> str | None:
    """One import against one of her listings elsewhere: "sure" (the same photo — or nearly, with a title that agrees),
    "doubt" (a title that matches without a photo to prove it, or photos close but not the same), or None."""
    if dist is not None and (dist <= SURE_DIST or (dist <= SAME_DIST and score >= 0.35)):
        return "sure"
    if dist is not None and dist <= NEAR_DIST and score >= 0.2:
        return "doubt"
    if score >= 0.62 and dist is None:
        return "doubt"                    # the title alone: never a match, never posted there either
    if dist is not None and dist <= SAME_DIST:
        return "doubt"
    return None


def find_duplicates(s: Settings, db: DB, elsewhere: dict[str, list[dict]], fetch=None) -> dict[str, dict]:
    """Every import against her own listings on each site: {listing id: {site: {"url", "title", "score", "dist",
    "verdict"}}} — the best one per site, recorded on the import (`dups`). The photos: her Poshmark listing's own (the
    item's downloaded ones, else her listing's addresses) against the other listing's cover."""
    fetch = fetch or _fetch
    covers: dict[str, object] = {}

    def cover_hash(url: str | None):
        if not url:
            return None
        if url not in covers:
            covers[url] = _phash_bytes(fetch(url))
        return covers[url]

    out: dict[str, dict] = {}
    for row in rows(db, (FOUND, MADE, READY)):
        rec = data_of(row)
        mine = _my_hashes(db, row, rec, fetch)
        found: dict[str, dict] = {}
        for site, listings in elsewhere.items():
            best = None
            for x in listings:
                score = _score(rec, x)
                theirs = cover_hash(x.get("cover"))
                dist = min((int(h - theirs) for h in mine), default=None) if theirs is not None and mine else None
                verdict = judge(score, dist)
                if verdict is None:
                    continue
                if verdict == "sure" and x.get("hidden"):
                    verdict = "doubt"         # her HIDDEN listing: not live, never adopted, nothing posted beside it
                rank = (verdict == "sure", -(dist if dist is not None else 99), score)
                if best is None or rank > best[0]:
                    best = (rank, {"url": x["url"], "title": x.get("title"), "score": score, "dist": dist,
                                   "verdict": verdict, "price": x.get("price"),
                                   "description": x.get("description"),
                                   **({"hidden": True} if x.get("hidden") else {})})
            if best is not None:
                found[site] = best[1]
        _set(db, row["listing_id"], dups=found)
        if found:
            out[row["listing_id"]] = found
    db.log(None, "import_duplicates", {"checked": len(rows(db, (FOUND, MADE, READY))), "found": {
        lid: {site: d["verdict"] for site, d in f.items()} for lid, f in out.items()}})
    return out


def _my_hashes(db: DB, row, rec: dict, fetch) -> list:
    if row["item_id"] and (it := db.item(row["item_id"])) is not None:
        hashes = [h for p in sorted((Path(it["dir"]) / "photos").glob("*.jpg")) if (h := _phash_file(p)) is not None]
        if hashes:
            return hashes
    return [h for url in (rec.get("photos") or [])[:6] if (h := _phash_bytes(fetch(url))) is not None]


def adopted_site(row, site: str) -> dict | None:
    """Her sure duplicate on this site, when it becomes the item's listing there (Vinted)."""
    d = dups_of(row).get(site)
    return d if d and d.get("verdict") == "sure" and site in ADOPT else None


def left_out(row, site: str) -> str | None:
    """Why this import goes to no new listing on `site` (None: it does, or it adopts hers): a doubtful duplicate there,
    or a sure one the agent can't take over (its SKU isn't ours)."""
    d = dups_of(row).get(site)
    if not d or d.get("verdict") == "cleared":           # "cleared": her word — not listed by her there
        return None
    if d.get("verdict") == "sure":
        if site in ADOPT:
            return None
        return (f"her own {crosslist.LABEL.get(site, site)} listing is this item (the same photo) — not listed twice; "
                f"it isn't the agent's (its SKU isn't ours), so a sale elsewhere doesn't end it: {d.get('url')}")
    if d.get("hidden"):
        return (f"her own {crosslist.LABEL.get(site, site)} listing “{str(d.get('title'))[:60]}”, hidden there, "
                f"is maybe this item — not posted there: {d.get('url')}")
    return (f"maybe her own {crosslist.LABEL.get(site, site)} listing “{str(d.get('title'))[:60]}” — not posted "
            f"there: {d.get('url')}")


# ---------------------------------------------------------------- 3. each one becomes an item

# Poshmark's code → our Condition (schema.Condition, pricing.condition_multiplier's keys; never Fair: a fair reading is
# Good). Live 2026-11-30 12:53 AM: "nwt" (Poshmark's own code) failed her NWT imports' price step — KeyError 'nwt'.
CONDITION = {"nwt": "NWT", "uln": "like_new", "ug": "good", "uf": "good"}
CONDITION_WORDS = {"nwt": "New With Tags", "uln": "Like New", "ug": "Good", "uf": "Fair"}

# Her own words that she wore it: NWT on her listing is then no NWT of ours (live 2026-11-30: "Like new tunic/dress
# Free people" — New With Tags on Poshmark, "Like new, worn twice" in her text — would have gone up "New with Tags").
# "Just tried on", "never worn", "can be worn with jeans" are none of these.
WORN = re.compile(r"\b(?:worn|wore|used)\s+(?:it\s+|them\s+)?(?:once|twice|a\s+(?:few|couple)\b|\d+\s*(?:x|times)\b|one\s+"
                  r"time|two\s+times|only\s+(?:once|twice)|briefly|lightly|gently)|\b(?:gently|lightly|barely)\s+(?:worn|"
                  r"used)\b|\bI\s+wore\b|\bpre-?(?:loved|owned)\b", re.IGNORECASE)
NOT_A_SIZE = {"os", "one size", "onesize", "o/s", "various", "n/a", "na", "none", "other", "-"}
REPAIR_KEY, REPAIR_VERSION = "imports_repaired", 4     # kv: the one-time repair of the first install's items
GRADE_WORDS = {"NWT": "New With Tags", "NWOT": "New without tags", "like_new": "Like New", "excellent": "Like New "
               "(excellent)", "good": "Good", "fair": "Good"}


def her_brand(rec: dict) -> str | None:
    """Her brand field as the item's brand: none when empty (the brand rule decides — her title is in the seller
    note); a stray period at its end dropped ("Rhythm." → "Rhythm": live 2026-11-30 the title read "Rhythm.. Plaid")."""
    b = str(rec.get("brand") or "").strip()
    if b.endswith(".") and "." not in b[:-1] and not b.lower().endswith(("co.", "inc.", "ltd.")):
        b = b[:-1].rstrip()
    return b or None


def her_size(rec: dict) -> str | None:
    """Her size field as her answer — only when it IS a size the sites list: "OS" / "One Size" / "Various" are none
    (live 2026-11-30: "size OS" on hats and a bag — the agent's own 134 titles never carry one — and "size Various"),
    nor an EU number on adult shoes ("37" with "size 7" in her title: titles are US only). Then the label, her title in
    the seller note, or WO58's decision gives the size, and the plan names it."""
    v = str(rec.get("size") or "").strip()
    if not v or v.lower() in NOT_A_SIZE:
        return None
    if rec.get("category") == "Shoes" and rec.get("department") in ("Women", "Men") and (
            m := re.fullmatch(r"(\d{2})(?:[.,]5)?", v)) and int(m[1]) >= 30:
        return None
    return v


def her_condition(rec: dict) -> str | None:
    """Her condition field as our Condition (`CONDITION`); NWT with her own words that she wore it is Like New."""
    cond = CONDITION.get(str(rec.get("condition") or ""))
    if cond == "NWT" and WORN.search(f"{rec.get('title') or ''}\n{rec.get('description') or ''}"):
        return "like_new"
    return cond


def her_answers(rec: dict) -> dict:
    """Her listing's brand, size and condition as the item's answers (`owner_*`; None: not one of hers)."""
    return {"owner_brand": her_brand(rec), "owner_size": her_size(rec), "owner_condition": her_condition(rec)}


def note_of(rec: dict) -> str:
    """Her listing as the seller note the extraction and the copy read: her own words, every fact of hers."""
    parts = [f"Her own Poshmark listing (her words — every fact in it is hers and stays in the listing): "
             f"Title: {rec.get('title')}"]
    if rec.get("description"):
        parts.append(f"Description: {rec['description']}")
    facts = [f"Brand: {rec['brand']}" if rec.get("brand") else "Brand: none given",
             f"Size: {rec['size']}" if her_size(rec) else None,     # "OS" / "Various" / EU 37 read back as a size
             f"Condition: {CONDITION_WORDS.get(str(rec.get('condition')), rec.get('condition'))}"
             if rec.get("condition") else None,
             f"Colours: {', '.join(rec['colors'])}" if rec.get("colors") else None,
             f"Original retail price: ${rec['original_price']:g}" if rec.get("original_price") else None]
    parts.append(" · ".join(x for x in facts if x))
    return "\n".join(parts)


def _jpeg(raw: bytes) -> bytes | None:
    try:
        from PIL import Image, ImageOps
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=93)
        return buf.getvalue()
    except Exception:  # noqa: BLE001
        return None


def _largest(url: str, fetch) -> bytes | None:
    """The photo at its largest: Poshmark's original (the address without its size prefix) when it answers, else the
    l_ copy it names."""
    p = urlparse(url)
    name = p.path.rsplit("/", 1)[-1]
    if re.match(r"^[lms]_", name):
        original = url.replace(f"/{name}", f"/{name[2:]}")
        raw = fetch(original)
        if raw and _jpeg(raw):
            return raw
    return fetch(url)


def make_item(s: Settings, db: DB, row, fetch=None) -> str | None:
    """Her listing as an item: the photos downloaded in her order into `work/import_<id>/item_01/photos`, a batch and
    an item (`import_of`; her price, brand, category, size and condition as her answers; her text the seller note), her
    Poshmark listing the item's Poshmark row, her text recorded as earlier values of ours. Returns the item id; None
    when no photo could be downloaded (the row says why)."""
    fetch = fetch or _fetch
    rec = data_of(row)
    lid = row["listing_id"]
    if row["item_id"]:
        return row["item_id"]
    base = s.path("work") / f"import_{lid}"
    photos_dir = base / "item_01" / "photos"
    photos_dir.mkdir(parents=True, exist_ok=True)
    names = []
    for n, url in enumerate(rec.get("photos") or [], 1):
        raw = _largest(url, fetch)
        jpg = _jpeg(raw) if raw else None
        if jpg is None:
            continue
        name = f"{n:02d}.jpg"
        (photos_dir / name).write_bytes(jpg)
        names.append(name)
    if not names:
        _set(db, lid, why="none of her photos could be downloaded")
        return None
    note = note_of(rec)
    with db.tx():
        bid = db.add_batch(f"import:{lid}", len(names))
        if bid is None:                                   # made before (a run cut short): its batch is there
            b = db.conn.execute("SELECT id FROM batches WHERE src_dir=?", (f"import:{lid}",)).fetchone()
            bid = b["id"]
        db.set_batch(bid, status="split", segmentation={"groups": [list(range(len(names)))], "import": lid})
        iid = db.add_item(bid, 1, str(base / "item_01"), note=note)
        # her brand / size / condition are her answers when they are real ones (`her_answers`); an EMPTY brand is no
        # "no brand" of hers (live 2026-11-30: "Kendall + Kylie Striped Swimsuit Set" — the brand in her title only —
        # lost it everywhere): the brand rule decides, from the label and her title in the seller note
        fields: dict = {"import_of": lid, "owner_price": int(round(float(rec.get("price") or 0))) or None,
                        **{k: v for k, v in her_answers(rec).items() if v is not None},
                        "hand_edits": json.dumps({k: {"was": [v]} for k, v in (
                            ("title", rec.get("title")), ("description", rec.get("description")),
                            ("brand", rec.get("brand"))) if v})}
        if rec.get("department") and rec.get("category"):
            fields["owner_category"] = json.dumps({"department": rec["department"], "category": rec["category"],
                                                   "subcategory": rec.get("subcategory")})
        if row["keep_text"]:
            fields["owner_title"] = rec.get("title")
        db.set_item(iid, **fields)
        db.upsert_listing(iid, "poshmark", status="posted", url=rec.get("url") or row["url"], listing_id=lid,
                          price=int(round(float(rec.get("price") or 0))) or None, posted_at=rec.get("listed_at"),
                          fields_json={"imported": lid, "adopted": True, "photos": names, "title": rec.get("title"),
                                       "description": rec.get("description"), "brand": rec.get("brand")})
        _set(db, lid, item_id=iid, state=MADE)
        db.log(iid, "import_made", {"listing": lid, "photos": len(names), "price": rec.get("price")})
    return iid


def make_items(s: Settings, db: DB, fetch=None, limit: int | None = None) -> list[str]:
    out = []
    for row in rows(db, (FOUND,)):
        if limit is not None and len(out) >= limit:
            break
        if (iid := make_item(s, db, row, fetch)) is not None:
            out.append(iid)
    return out


def _plain_renders(renders: dict) -> dict | None:
    """Every site's title and description with "per the seller's note" and the like taken out (copy.no_attribution);
    None when nothing said it."""
    from thrift_agent.brain.copy import no_attribution
    changed = False
    for rd in renders.values():
        if not isinstance(rd, dict):
            continue
        for k in ("title", "description"):
            if isinstance(rd.get(k), str) and (plain := no_attribution(rd[k])) != rd[k]:
                rd[k], changed = plain, True
    return renders if changed else None


def repair(db: DB) -> list[str]:
    """The worker's start, ONCE per REPAIR_VERSION (kv): the items the first installs made (2026-11-30 12:53 AM) get
    the answers `her_answers` gives now — Poshmark's own code "nwt" renamed (it failed the price step), a "no brand"
    made from her EMPTY brand field taken back, "OS" / "Various" / an EU shoe number no size of hers, "worn twice" no
    NWT, a stray period off her brand — and each changed item not let in yet goes back to the worker to be written
    again. Once only: a correction made afterwards (`thrift edit`) is never undone. Returns the items put right."""
    try:
        done = int(db.kv_get(REPAIR_KEY) or 0)
    except ValueError:
        done = 0
    if done >= REPAIR_VERSION:
        return []
    fixed = []
    for it in db.conn.execute("SELECT i.*, m.data AS her, m.state AS import_state FROM items i JOIN imports m ON "
                              "m.item_id = i.id WHERE i.import_of IS NOT NULL").fetchall():
        if it["import_state"] not in WAITING:
            continue                                     # let in already: its sites have it — never changed here
        if (said := _plain_renders(loads(it["renders"]) or {})) is not None:     # v4: "per the seller's note"
            db.set_item(it["id"], renders=said)
            db.log(it["id"], "import_repaired", {"text": "attribution taken out"})
            fixed.append(it["id"])
        rec = loads(it["her"]) or {}
        want = {**her_answers(rec), "note": note_of(rec)}  # v3: the note told the model "Size: OS" — read back
        values = {k: v for k, v in want.items() if it[k] != v}
        lost = done < 3 and any("brand missing from title" in str(r)
                                for r in (loads(it["gate"]) or {}).get("reasons") or [])
        if not values and not lost:                      # v3: "l*space" lost from its title (titles.display_brand)
            continue
        if it["status"] in ("failed", STATUS, "ready"):
            values["status"] = "new"
        if not values:
            continue
        db.set_item(it["id"], **values)
        db.log(it["id"], "import_repaired", {**{k: [it[k], v] for k, v in values.items() if k != "status"},
                                            "was": it["status"], "now": values.get("status", it["status"])})
        fixed.append(it["id"])
    db.kv_set(REPAIR_KEY, str(REPAIR_VERSION))
    return list(dict.fromkeys(fixed))


# ---------------------------------------------------------------- after the worker's processing

MEASURE = re.compile(r"\b\d+(?:[.,]\d+)?\s*(?:\"|”|''|in\b|inch(?:es)?\b|cm\b|mm\b)|pit\s*to\s*pit|\bp2p\b|\bptp\b|"
                     r"\b(?:length|inseam|rise|waist|bust|chest|hips?|shoulders?|sleeves?|across|laid\s+flat|"
                     r"measure\w*|heel\s+height)\b", re.IGNORECASE)
FLAW = re.compile(r"\b(?:flaws?|defects?|imperfect\w*|missing|repair\w*|marks?|spots?|stains?|snags?|holes?|tears?|"
                  r"pilling|piling|fad(?:e|ed|ing)|discolou?r\w*|scuff\w*|scratch\w*|wear|worn|loose\s+threads?|"
                  r"pulls?|run|dent\w*|crack\w*|peel\w*)\b", re.IGNORECASE)
MATERIAL = re.compile(r"\b(?:cotton|silk|wool|cashmere|linen|leather|suede|polyester|nylon|spandex|elastane|lycra|"
                      r"rayon|viscose|acrylic|modal|lyocell|tencel|alpaca|mohair|merino|angora|down|feather|faux|"
                      r"vegan|satin|velvet|denim|sequin\w*|lined|lining)\b|\d+\s*%", re.IGNORECASE)
NEW = re.compile(r"\b(?:never\s+(?:been\s+)?worn|unworn|brand\s+new|new\s+with(?:out)?\s+tags?|nwt|nwot|tags?\s+"
                 r"(?:still\s+)?attached|worn\s+(?:once|twice|a\s+few\s+times)|only\s+worn|tried\s+on)\b", re.IGNORECASE)
RETAIL = re.compile(r"\b(?:retail\w*|original(?:ly)?\s+(?:price|priced|cost)|msrp|paid)\b|\$\s?\d+|\d+\s?\$", re.IGNORECASE)
BUNDLE = re.compile(r"\b(?:bundles?|smoke[\s-]*free|pet[\s-]*free|same[\s-]*day|next[\s-]*day)\b", re.IGNORECASE)
KINDS = (("new", NEW), ("bundle", BUNDLE), ("retail", RETAIL), ("measurement", MEASURE), ("flaw", FLAW),
         ("material", MATERIAL))           # the first that fits names the line ("never worn" is no flaw)
NOISE = re.compile(r"^(?:#\S+\s*)+$|^\W*$")


def her_lines(description: str | None) -> list[tuple[str, str]]:
    """Every factual line of hers, word for word: (kind, line) for each line or sentence of her description that gives
    a measurement, a flaw, a material, "never worn" and the like, a retail price, a bundle or shipping note. Lines of
    hashtags and empty ones are no facts."""
    out, seen = [], set()
    text = str(description or "").replace("\r\n", "\n")
    for line in text.split("\n"):
        line = line.strip(" \t•-*·")
        if not line or NOISE.match(line):
            continue
        parts = [line] if len(line) <= 160 else [p.strip() for p in re.split(r"(?<=[.!?])\s+", line) if p.strip()]
        for part in parts:
            kind = next((k for k, rx in KINDS if rx.search(part)), None)
            key = re.sub(r"\W+", " ", part.lower()).strip()
            if kind and key and key not in seen:
                seen.add(key)
                out.append((kind, part))
    return out


def _numbers(text: str) -> list[str]:
    return re.findall(r"\d+(?:[.,]\d+)?", text or "")


def said(line: str, text: str) -> bool:
    """Does `text` already say her line — every number of it, and most of its words?"""
    low = (text or "").lower()
    if any(n not in low for n in _numbers(line)):
        return False
    words = [w for w in re.findall(r"[a-z]{4,}", line.lower())]
    if not words:
        return True
    return sum(1 for w in words if w in low) >= 0.6 * len(words)


def keep_her_facts(description: str, her: list[tuple[str, str]]) -> tuple[str, list[str]]:
    """The agent's description with every fact of hers it doesn't already say added, in her own words, after it (a
    closing "Brand: X" line stays last). Returns (the text, the lines added). Nothing else is ever added."""
    added = [line for _kind, line in her if not said(line, description)]
    if not added:
        return description, []
    lines = description.rstrip().split("\n")
    tail = [lines.pop()] if lines and re.match(r"(?i)^brand: ", lines[-1].strip()) else []
    body = "\n".join(lines).rstrip()
    return "\n".join([body, "", *added, *tail]).strip(), added


def status_for(db: DB, iid: str) -> str:
    """The import item's status after its processing: `imported` until it is let in, then `posted` (its Poshmark
    listing — hers — is live)."""
    row = row_of_item(db, iid)
    return "posted" if row is not None and row["state"] in (QUEUED, LIVE, DONE) else STATUS


def processed(s: Settings, db: DB, iid: str) -> dict:
    """The worker's hook once the item is processed: her facts kept in the agent's description (or her text kept
    whole: "keep her text"), the size decided when her listing gave none (WO58), what needs her named for the plan.
    Returns {"added", "notes"}."""
    from thrift_agent import pipeline
    row = row_of_item(db, iid)
    it = db.item(iid)
    if row is None or it is None:
        return {}
    rec = data_of(row)
    renders = loads(it["renders"]) or {}
    posh = renders.get("poshmark") or {}
    notes: list[str] = []
    added: list[str] = []
    if row["keep_text"]:
        _her_text(renders, rec)
        db.set_item(iid, renders=renders, owner_title=rec.get("title"))
    elif posh.get("description") is not None:
        text, added = keep_her_facts(str(posh.get("description") or ""), her_lines(rec.get("description")))
        if added:
            for mp, r in renders.items():
                if isinstance(r, dict) and r.get("description") is not None:
                    r["description"] = keep_her_facts(str(r["description"]), her_lines(rec.get("description")))[0]
            db.set_item(iid, renders=renders)
            db.log(iid, "import_facts_kept", {"lines": added})
    if not her_size(rec):
        size = None
        try:
            size = pipeline.settle_size(s, db, iid)
        except Exception as e:  # noqa: BLE001 — a size the agent can't settle is the mapping's (WO58)
            db.log(iid, "error", f"import size: {type(e).__name__}: {e}"[:200])
        shown = size or (loads(db.item(iid)["renders"]) or {}).get("poshmark", {}).get("size")
        if not rec.get("size"):
            if size:
                notes.append(f"no size on her listing — listed as {size} (my pick)")
        elif str(rec["size"]).strip().lower() not in ("os", "one size", "onesize", "o/s") or (
                shown and str(shown).lower() not in ("os", "one size")):
            notes.append(f"her size field says “{rec['size']}” — not a size the sites list as it is; listed as "
                         f"{shown or 'one size'}" + (" (my pick)" if size else ""))
    if not rec.get("condition"):
        cond = ((loads(it["facts"]) or {}).get("condition") if it["facts"] else None) or "?"
        notes.append(f"no condition on her listing — read from the photos as {GRADE_WORDS.get(cond, cond)}")
    elif rec.get("condition") == "uf":
        notes.append("her listing says Fair — listed as Good (never Fair)")
    elif rec.get("condition") == "nwt" and her_condition(rec) != "NWT":
        said_ = WORN.search(f"{rec.get('title') or ''}\n{rec.get('description') or ''}")
        notes.append(f"her listing says New With Tags but her text says “{said_[0] if said_ else 'worn'}” — listed "
                     "as Like New")
    read = db.conn.execute("SELECT detail FROM events WHERE ref=? AND kind='import_brand_read' ORDER BY rowid DESC "
                           "LIMIT 1", (iid,)).fetchone()
    if rec.get("brand_fixed"):
        notes.append(f"her brand “{rec.get('brand')}” → “{rec['brand_fixed']}” (the label; the owner's word)")
    elif read is not None and (got := loads(read["detail"]) or {}):
        from thrift_agent import brands
        theirs, mine = rec.get("brand"), got.get("brand")
        if theirs and mine and float(got.get("confidence") or 0) >= 0.85 and got.get("seen") == "read" and (
                brands.key(theirs) != brands.key(mine)) and not (
                brands.extends(theirs, mine) or brands.extends(mine, theirs)):
            notes.append(f"her brand is “{theirs}”, the label reads “{mine}” — kept hers")
    if not rec.get("brand"):                             # no brand field of hers: the brand rule's decision, named
        final = ((loads(it["facts"]) or {}).get("brand") or {}) if it["facts"] else {}
        value = final.get("value") if isinstance(final, dict) else None
        notes.append(f"no brand on her listing — listed as “{value}” (read from {final.get('source') or 'the photos'})"
                     if value else "no brand on her listing — none read, listed without one")
    gate = loads(it["gate"]) or {}
    twin = next((r for r in gate.get("reasons") or [] if "looks like item" in str(r)), None)
    values: dict = {"data": {**rec, "notes": notes}}
    if row["state"] in (MADE, READY):                    # let in already: its state is the pace's
        values["state"] = READY
        if twin:
            m = re.search(r"looks like item (\S+) \((.*?)\) —", str(twin))
            other = (m[2] or m[1]) if m else "another item"
            values.update(state=LEFT, why=f"the same photos as {other} — maybe listed twice already: not imported")
    _set(db, row["listing_id"], **values)
    return {"added": added, "notes": notes}


def _her_text(renders: dict, rec: dict) -> None:
    """"keep her text": her own title and description on every site's render."""
    for r in renders.values():
        if isinstance(r, dict):
            r["title"] = rec.get("title") or r.get("title")
            r["description"] = rec.get("description") or r.get("description")


def brand_read(db: DB, iid: str, facts) -> None:
    """The model's own brand reading, before her brand is applied over it (`processed` compares them)."""
    try:
        db.log(iid, "import_brand_read", {"brand": facts.brand.value, "confidence": facts.brand.confidence,
                                          "source": facts.brand.source,
                                          "seen": getattr(facts, "brand_seen", None)})
    except AttributeError:
        pass


# ---------------------------------------------------------------- 5. the pace

def started(s: Settings | None, db: DB, now: datetime | None = None) -> str | None:
    """Why nothing is let in now (None: the imports run): her / his "go", the switch, the relist speed-up still on."""
    from thrift_agent import relistcycle
    now = now or _now()
    if s is None or not s.get("imports.enabled", True):
        return "switched off (imports.enabled)"
    if not db.kv_get(GO_KEY):
        return "waiting for “go”"
    if rush(s, db, now) is None and relistcycle.boost(s, now) is not None and \
            not relistcycle.boost_settled(s, db, now):
        return "the relist speed-up is still under way (they start as soon as its relisting is finished)"
    if (first := s.get("imports.start")) and local_day(s, now) < str(first)[:10]:
        return f"starts {first}"
    if s.get("imports.hold_for_release") and not db.kv_get(RELEASE_KEY):
        return "held until the owner's corrections are in (thrift import --release)"
    if (hold := s.get("imports.not_before")) and (t := _t(hold)) is not None and now < t:
        # the owner's corrections land before the first import goes up (Alex, 2026-11-30 evening)
        return f"held until {t.astimezone(_tz(s)).strftime('%I:%M %p').lstrip('0')} (the owner's corrections first)"
    return None


def per_day(s: Settings | None, db: DB) -> int:
    raw = (s.get("imports.per_day") if s is not None else None) or PER_DAY
    if str(raw).strip().lower() == "all":                  # the owner, 2026-11-30: "all 44 up tonight"
        return ALL
    try:
        n = int(raw)
    except (TypeError, ValueError):
        n = PER_DAY
    if slowed(db):
        n = max(1, n // 2)                                 # a site pushed back: half the pace, every site
    return n


# ---------------------------------------------------------------- the rush (the owner, 2026-11-30 ~7 PM)
# "all 44 up tonight, not 12 a day … for tonight and Tue Dec 1": `imports.rush` {until, caps} — while it runs and
# until every import is up: no daily limit, Depop's / Vinted's (and eBay's) daily cap raised, every item queued on
# each of its sites at once (each site posts in its own time; one that is paused or at its cap holds only itself),
# eBay from December's free listings (never a paid one), no new relist started (the ones under way go on), one
# private line an hour. It ends by itself when all are up, or at `until` (Wed Dec 2): caps back, relists 10 a day.

ALL = 10_000                                               # imports.per_day "all"
RUSH_SAID = "import_rush_said"                             # kv {"at", "done"} — the hourly line, the last one
_UP: dict = {}                                             # all_up's answer, kept 30 s (it is asked each turn)


def all_up(db: DB) -> bool:
    """Every import is up on each of its sites (eBay's late row included) or settled for good: none waits, none is
    queued / posting / failed (set aside: still to go up)."""
    for r in rows(db):
        if r["state"] in (SKIPPED, LEFT):
            continue
        if r["state"] in WAITING or not r["item_id"]:
            return False
        mine = db.listings_for(r["item_id"])
        if any(x["status"] in ("queued", "posting", "failed") for x in mine):
            return False
        if "ebay" in late_sites(db, r["item_id"]) and not any(x["marketplace"] == "ebay" for x in mine):
            return False
    return bool(rows(db))


def _all_up(db: DB) -> bool:
    key = str(getattr(db, "path", id(db)))
    hit = _UP.get(key)
    if hit is not None and time.monotonic() - hit[0] < 30:
        return hit[1]
    got = all_up(db)
    _UP[key] = (time.monotonic(), got)
    return got


def rush(s: Settings | None, db: DB | None, now: datetime | None = None) -> dict | None:
    """The rush in force now (None: off — not set, past `until`, or every import up)."""
    r = s.get("imports.rush") if s is not None else None
    if not isinstance(r, dict):
        return None
    now = now or _now()
    if (until := _t(r.get("until"))) is not None and now >= until:
        return None
    if db is not None and rows(db) and _all_up(db):
        return None
    return r


def rush_cap(s: Settings | None, db: DB | None, mp: str, now: datetime | None = None) -> int | None:
    caps = ((rush(s, db, now) or {}).get("caps") or {})
    try:
        return int(caps[mp]) if mp in caps else None
    except (TypeError, ValueError):
        return None


def slowed(db: DB) -> dict:
    data = loads(db.kv_get(SLOW_KEY)) or {}
    return data if isinstance(data, dict) else {}


def _midnight(s: Settings | None, now: datetime) -> str:
    local = now.astimezone(_tz(s)).replace(hour=0, minute=0, second=0, microsecond=0)
    return local.astimezone(UTC).isoformat(timespec="seconds")


def let_in_today(s: Settings | None, db: DB, now: datetime | None = None) -> int:
    day = local_day(s, now)
    return sum(1 for r in db.conn.execute("SELECT let_in_at FROM imports WHERE let_in_at IS NOT NULL")
               if (t := _t(r["let_in_at"])) is not None and local_day(s, t) == day)


def _relists_left(db: DB, site: str) -> int:
    """The relist cycle's rows on this site still to post today: due, skipped for later today or deleted and waiting."""
    return int(db.conn.execute("SELECT COUNT(*) FROM relist_sites s JOIN relist_cycles c ON c.item_id=s.item_id AND "
                               "c.cycle=s.cycle WHERE s.marketplace=? AND s.state IN ('due', 'deleted') AND "
                               "c.state='running'", (site,)).fetchone()[0])


def room(s: Settings, db: DB, site: str, now: datetime | None = None) -> int:
    """How many more new listings this site can take today for imports: its daily cap, less today's listings, the
    listings already waiting there, the relist rows still to post, and RESERVE for her new shares."""
    now = now or _now()
    cap = crosslist.daily_cap(s, site, db, now)
    waiting = int(db.conn.execute("SELECT COUNT(*) FROM listings l JOIN items i ON i.id=l.item_id WHERE l.marketplace=? "
                                  "AND l.status IN ('queued', 'posting') AND COALESCE(i.test, 0)=0",
                                  (site,)).fetchone()[0])
    relists = _relists_left(db, site)
    return cap - db.listed_since(_midnight(s, now), site) - waiting - relists - RESERVE


def _month(s: Settings | None, now: datetime) -> str:
    return now.astimezone(_tz(s)).strftime("%Y-%m")


def ebay_budget(db: DB) -> dict:
    plan = loads(db.kv_get(PLAN_KEY)) or {}
    return plan.get("ebay") if isinstance(plan.get("ebay"), dict) else {}


def ebay_room(s: Settings | None, db: DB, now: datetime | None = None) -> int | None:
    """Imports eBay may still take this month (the plan's room in her free listings); None: no limit known (a month
    after the plan's — every import left by then fits)."""
    now = now or _now()
    month = _month(s, now)
    budget = ebay_budget(db)
    if budget and month < min(budget):
        return 0                    # before the plan's month (the owner: "eBay … on December's free listings")
    if month not in budget:
        return None
    used = sum(1 for r in db.conn.execute("SELECT data FROM imports WHERE let_in_at IS NOT NULL")
               if (loads(r["data"]) or {}).get("ebay_month") == month)
    return int(budget[month]) - used


def targets(s: Settings, db: DB, row) -> list[str]:
    """The new sites this import goes to: every cross-list site that is on, less those where a duplicate of hers keeps
    it out (`left_out`) or is adopted (`adopted_site`)."""
    on = crosslist.enabled(s)
    return [mp for mp in SITES if mp in on and left_out(row, mp) is None and adopted_site(row, mp) is None]


def let_in(s: Settings, db: DB, now: datetime | None = None) -> list[str]:
    """Today's imports let in, oldest listing first: up to `per_day` a New York day, while every new site it goes to
    has room today (eBay: its month's room in her free listings — an item over it goes without eBay, which follows
    next month). Returns the items let in."""
    now = now or _now()
    if started(s, db, now) is not None:
        return []
    left = per_day(s, db) - let_in_today(s, db, now)
    rushing = rush(s, db, now) is not None         # the owner, 2026-11-30: each site that has room now, the rest follow
    out: list[str] = []
    for row in rows(db, (READY,)):
        if left <= 0:
            break
        it = db.item(row["item_id"]) if row["item_id"] else None
        if it is None or it["status"] != STATUS:
            continue
        posh = db.listing(row["item_id"], "poshmark")
        if posh is None or posh["status"] != "posted":     # her listing sold or came down meanwhile: nothing to import
            _set(db, row["listing_id"], state=LEFT, why=f"her Poshmark listing is {posh['status'] if posh else 'gone'}")
            continue
        sites = targets(s, db, row)
        if not rushing:
            rooms = {mp: room(s, db, mp, now) for mp in sites if mp != "ebay"}
            if any(n <= 0 for n in rooms.values()):
                break                                      # a site has no room today: tomorrow, in the same order
        late: list[str] = []
        if "ebay" in sites:
            er = ebay_room(s, db, now)
            if (er is not None and er <= 0) or (not rushing and room(s, db, "ebay", now) <= 0):
                sites = [mp for mp in sites if mp != "ebay"]
                late = ["ebay"]
        _let_in_one(s, db, row, sites, late, now)
        out.append(row["item_id"])
        left -= 1
    return out


def _let_in_one(s: Settings, db: DB, row, sites: list[str], late: list[str], now: datetime) -> None:
    iid, lid = row["item_id"], row["listing_id"]
    rec = data_of(row)
    stamp = _iso(now)
    adopted = {mp: d for mp in ADOPT if (d := adopted_site(row, mp)) is not None and mp in crosslist.enabled(s)}
    with db.tx():
        for mp, d in adopted.items():
            if db.listing(iid, mp) is None:
                db.upsert_listing(iid, mp, status="posted", url=d["url"], listing_id=listing_id_from(mp, d["url"]),
                                  price=int(round(float(_money(d.get("price")) or rec.get("price") or 0))) or None,
                                  posted_at=stamp, fields_json={"imported": lid, "adopted": True,
                                                                "title": d.get("title"),
                                                                "description": d.get("description")})
        crosslist.queue(s, db, iid, sites, why="import (WO73)")
        db.set_item(iid, status="posted")
        _set(db, lid, state=QUEUED, let_in_at=stamp, late=late or None,
             data={**rec, **({"ebay_month": _month(s, now)} if "ebay" in sites else {})})
        db.log(iid, "import_let_in", {"listing": lid, "sites": sites, "adopted": list(adopted), "late": late})
    if not row["keep_text"]:
        queue_text(db, iid, row, adopted)
    if rec.get("brand_fixed"):                       # the owner's brand correction: her Poshmark listing's field too
        from thrift_agent import edits
        edits.queue_brand(s, db, iid, ["poshmark"], brand=rec["brand_fixed"])


def queue_text(db: DB, iid: str, row, adopted: dict) -> list[str]:
    """ONE text edit on her Poshmark listing (title and description — never the brand: none of its three brand edits)
    and on each adopted listing: the agent's text, carrying what the site shows now (hers) so an edit she made there
    meanwhile is left as it is (edits.run_one)."""
    from thrift_agent import edits
    it = db.item(iid)
    posh = (loads(it["renders"]) or {}).get("poshmark") or {}
    rec = data_of(row)
    payloads: dict[str, dict] = {}
    title, desc = posh.get("title"), posh.get("description")
    if title and (title != rec.get("title") or desc != rec.get("description")):
        payloads["poshmark"] = {"title": title, "description": desc, "expect_title": rec.get("title"),
                                "expect_description": rec.get("description"), "import": True}
    for mp, d in adopted.items():
        if title:
            payloads[mp] = {"title": title, "description": desc, "expect_title": d.get("title"),
                            **({"expect_description": d["description"]} if d.get("description") else {}),
                            "import": True}
    return edits.queue(db, iid, "text", payloads) if payloads else []


def late_sites(db: DB, iid: str) -> list[str]:
    row = row_of_item(db, iid)
    late = loads(row["late"]) if row is not None and row["late"] else None
    return late if isinstance(late, list) else []


def let_in_late(s: Settings, db: DB, now: datetime | None = None) -> list[str]:
    """eBay's turn for the imports that went without it (her free listings of that month were taken): from the next
    month, oldest first, while this month's room lasts."""
    now = now or _now()
    if started(s, db, now) is not None or "ebay" not in crosslist.enabled(s):
        return []
    out = []
    for row in rows(db, (QUEUED, LIVE, DONE)):
        if "ebay" not in late_sites(db, row["item_id"]) or db.listing(row["item_id"], "ebay") is not None:
            continue
        er = ebay_room(s, db, now)
        if (er is not None and er <= 0) or (rush(s, db, now) is None and room(s, db, "ebay", now) <= 0):
            break
        it = db.item(row["item_id"])
        if it is None or it["status"] != "posted":
            continue
        with db.tx():
            crosslist.queue(s, db, row["item_id"], ["ebay"], why="import (WO73): eBay's month")
            _set(db, row["listing_id"], late=["ebay"], data={**data_of(row), "ebay_month": _month(s, now)})
        out.append(row["item_id"])
    return out


def clock_skip(db: DB, iid: str, rows_=None) -> set[str]:
    """The sites the price-drop clock leaves out for an import: her adopted listings while they are still hers (the
    old dates of listings she made by hand say nothing of the agent's cycle — her Poshmark listing went up in May), and
    eBay when it went up a month after the others."""
    row = row_of_item(db, iid)
    if row is None:
        return set()
    out = set(late_sites(db, iid))
    for r in rows_ if rows_ is not None else db.listings_for(iid):
        if _adopted_row(r) and r["status"] == "posted":
            out.add(r["marketplace"])
    return out


def _adopted_row(r) -> bool:
    """The row holds one of HER listings (her Poshmark listing, an adopted Vinted one) — until a relist of ours
    replaces it (a new listing's fields carry no `adopted`)."""
    fields = (loads(r["fields_json"]) or {}) if r["fields_json"] else {}
    return bool(fields.get("adopted") and fields.get("imported"))


def card_held(db: DB, iid: str) -> bool:
    """An import's ✅ card waits for its first NEW site (her own listings live alone are no news)."""
    if not is_import(db, iid):
        return False
    skip = clock_skip(db, iid)
    return not any(r["status"] == "posted" and r["marketplace"] not in skip for r in db.listings_for(iid))


def follow(s: Settings, db: DB, now: datetime | None = None) -> list[str]:
    """Each import let in: `live` once its first new site is up, `done` once every site it was let in on is settled."""
    now = now or _now()
    out = []
    for row in rows(db, (QUEUED, LIVE)):
        listing = db.listings_for(row["item_id"])
        new = [r for r in listing if r["marketplace"] != "poshmark" and not _adopted_row(r)]
        live = [t for r in new if r["status"] == "posted" and (t := _t(r["posted_at"]))]
        if row["state"] == QUEUED and live:
            _set(db, row["listing_id"], state=LIVE, live_at=_iso(min(live)))
            out.append(row["item_id"])
        if new and all(r["status"] not in ("queued", "posting") for r in new) and (live or row["state"] == LIVE):
            _set(db, row["listing_id"], state=DONE, done_at=_iso(now))
    return out


def pushback(s: Settings, db: DB, now: datetime | None = None) -> list[str]:
    """A site that refused an import's new listing with words of a limit or a refusal (relistcycle.PUSHBACK), or that
    is stopped by a sign-in / CAPTCHA / check page: the imports go at half their pace from now, said ONCE (🐢)."""
    from thrift_agent import relistcycle
    now = now or _now()
    if started(s, db, now) is not None:
        return []
    slow = slowed(db)
    out = []
    mine = items(db)
    for site in SITES:
        if site in slow:
            continue
        why = None
        for r in db.conn.execute("SELECT item_id, error FROM listings WHERE marketplace=? AND status IN ('failed', "
                                 "'skipped') AND updated_at >= ?", (site, _midnight(s, now))):
            if r["item_id"] in mine and relistcycle.PUSHBACK.search(str(r["error"] or "")):
                why = str(r["error"])[:120]
                break
        if why is None and crosslist.account_blocked(db, site):
            why = "it shows a sign-in / CAPTCHA / check page"
        if why is None:
            continue
        slow[site] = {"since": _iso(now), "why": why}
        db.kv_set(SLOW_KEY, json.dumps(slow))
        n = per_day(s, db)
        if n >= ALL:                                       # the rush: a site holds only itself (its own pause)
            notify.say(f"🐢 {crosslist.LABEL.get(site, site)} pushed back on the imports ({why}) — only "
                       f"{crosslist.LABEL.get(site, site)} waits; the other sites go on.")
        else:
            notify.say(f"🐢 {crosslist.LABEL.get(site, site)} pushed back on the imports ({why}) — they go at half "
                       f"their pace now: {n} a day.")
        out.append(site)
    return out


def tick(s: Settings, db: DB, now: datetime | None = None) -> dict:
    """The poster's housekeeping (never in the quiet hours — the caller's quiet_hold): today's imports let in, eBay's
    late ones, each one followed, a site that pushed back slowed, the day's progress line."""
    now = now or _now()
    got: dict = {}
    for name, job in (("pushback", pushback), ("let_in", let_in), ("late", let_in_late), ("follow", follow),
                      ("progress", progress), ("rush", rush_progress)):
        try:
            got[name] = job(s, db, now)
        except Exception as e:  # noqa: BLE001 — one job never stops the others (nor the housekeeping)
            db.log(None, "import_tick_failed", f"{name}: {type(e).__name__}: {e}"[:200])
    return got


# ---------------------------------------------------------------- 6. what she sees

def counts(db: DB) -> dict:
    """{"total", "let_in", "live", "sites": {site: live}, "waiting", "skipped", "left"} over every import."""
    all_ = rows(db)
    taken = [r for r in all_ if r["state"] in (QUEUED, LIVE, DONE)]
    sites = {mp: 0 for mp in SITES}
    for r in taken:
        for x in db.listings_for(r["item_id"]):
            if x["marketplace"] in sites and x["status"] == "posted":
                sites[x["marketplace"]] += 1
    return {"total": len([r for r in all_ if r["state"] not in (SKIPPED, LEFT)]), "let_in": len(taken),
            "live": len([r for r in taken if r["state"] in (LIVE, DONE)]), "sites": sites,
            "waiting": len([r for r in all_ if r["state"] in WAITING]),
            "skipped": len([r for r in all_ if r["state"] == SKIPPED]),
            "left": len([r for r in all_ if r["state"] == LEFT])}


def progress_text(s: Settings | None, db: DB, now: datetime | None = None) -> str:
    c = counts(db)
    head = (f"📥 Imported {c['live']} of {c['total']} · " + " · ".join(
        f"{crosslist.LABEL[mp]} {n}" for mp, n in c["sites"].items()))
    why = started(s, db, now)
    tail = f" · waiting: {c['waiting']}" + (f" ({why})" if why and c["waiting"] else
                                             f" (next {per_day(s, db)} tomorrow)" if c["waiting"] else "")
    queued = c["let_in"] - c["live"]
    return head + (f" · {queued} on their way" if queued else "") + tail + (
        " · 🐢 half pace: " + ", ".join(crosslist.LABEL.get(mp, mp) for mp in slowed(db)) if slowed(db) else "")


def progress(s: Settings, db: DB, now: datetime | None = None) -> str | None:
    """ONE private line a day while the imports run, once the day's are settled (nothing on its way) or at 9:30 PM."""
    now = now or _now()
    if started(s, db, now) is not None or not rows(db):
        return None
    day = local_day(s, now)
    if db.kv_get(PROGRESS_KEY) == day or not let_in_today(s, db, now):
        return None
    local = now.astimezone(_tz(s))
    on_way = [r for r in rows(db, (QUEUED,))]
    if on_way and (local.hour, local.minute) < LINE_LATEST:
        return None
    text = progress_text(s, db, now)
    db.kv_set(PROGRESS_KEY, day)
    notify.say(text)
    return text


def beat(s: Settings | None, db: DB, now: datetime | None = None) -> dict:
    """The heartbeat's `imports`: {"day", "today": items live on their first new site today, "total", "live",
    "waiting"} — thrift-api's 9 PM "Today:" line says "· N imported"."""
    now = now or _now()
    day = local_day(s, now)
    c = counts(db)
    today = sum(1 for r in rows(db, (LIVE, DONE)) if (t := _t(r["live_at"])) is not None and local_day(s, t) == day)
    return {"day": day, "today": today, "total": c["total"], "live": c["live"], "waiting": c["waiting"]}


# ---------------------------------------------------------------- 4. the plan

GO = re.compile(r"^\s*go(?:\s+(?:the\s+)?imports?)?\s*[.!]?\s*$", re.IGNORECASE)
SKIP = re.compile(r"^\s*skip\s+(.+?)\s*$", re.IGNORECASE | re.DOTALL)
KEEP = re.compile(r"^\s*keep\s+(?:her|my|the|your)\s+(?:own\s+)?(?:text|wording|words|description)s?\b[\s:,—-]*(.*)$",
                  re.IGNORECASE | re.DOTALL)


def _short(text: str | None, n: int) -> str:
    t = " ".join(str(text or "").split())
    return t if len(t) <= n else t[: n - 1].rstrip() + "…"


def _site_price(row, mp: str, price: float | None) -> str:
    if price is None:
        return "?"
    if mp != "ebay":
        return f"${price:g}"
    try:
        from thrift_agent.ebay import fees
        return f"≈${fees.price_for(price):g}"
    except Exception:  # noqa: BLE001 — no fee table: the formula's at the post
        return "eBay's formula"


def match(db: DB, words: str, states: tuple[str, ...] = (FOUND, MADE, READY)) -> list:
    """The imports whose title holds every one of these words (whole words, any order)."""
    want = [w for w in re.findall(r"[a-z0-9]+", words.lower()) if len(w) > 1]
    if not want:
        return []
    out = []
    for r in rows(db, states):
        have = set(re.findall(r"[a-z0-9]+", str(r["title"] or "").lower()))
        if all(w in have for w in want):
            out.append(r)
    return out


def ebay_plan(s: Settings | None, db: DB, n: int, now: datetime | None = None) -> dict:
    """December's free eBay listings (250 from the 1st) against what else will use them: the relists due that month
    on eBay and her new shares at their pace of the last 30 days. {"month", "free", "relists", "shares", "room",
    "now", "later"}."""
    from thrift_agent import pricedrop
    now = now or _now()
    start = _start_day(s, now)                             # the month the imports begin in
    first = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    nxt = (first + timedelta(days=32)).replace(day=1)
    month = first.strftime("%Y-%m")
    relists = 0
    for it in db.conn.execute("SELECT * FROM items WHERE status='posted'").fetchall():
        rows_ = db.listings_for(it["id"])
        if not any(r["marketplace"] == "ebay" and r["status"] == "posted" for r in rows_):
            continue
        due = pricedrop.relist_due(db, it, rows_, now)
        if due is not None and first <= due.astimezone(_tz(s)) < nxt:
            relists += 1
    since = _iso(now - timedelta(days=30))
    made = db.conn.execute("SELECT COUNT(*) FROM listings l JOIN items i ON i.id=l.item_id WHERE l.marketplace='ebay' "
                           "AND l.posted_at >= ? AND i.import_of IS NULL AND COALESCE(l.fields_json, '') NOT LIKE "
                           "'%relisted_from%'", (since,)).fetchone()[0]
    try:
        from thrift_agent.ebay import backfill
        made -= len([i for i in backfill.items(db) if (r := db.listing(i, "ebay")) is not None and r["posted_at"]
                     and r["posted_at"] >= since])
    except Exception:  # noqa: BLE001
        pass
    shares = round(max(0, made) / 30 * (nxt - first).days)
    free = int((s.get("imports.ebay_free") if s is not None else None) or EBAY_FREE)
    room_ = max(0, free - relists - shares - EBAY_MARGIN)
    return {"month": month, "free": free, "relists": relists, "shares": shares, "room": room_,
            "now": min(n, room_), "later": max(0, n - room_), "next": nxt.strftime("%Y-%m")}


def _start_day(s: Settings | None, now: datetime) -> datetime:
    """The first day the imports may run: the relist speed-up's last day (they start once its relisting is finished —
    the owner, 2026-11-30: "start the import as soon as the relisting is finished, today with whatever room is left"),
    or the settings' start."""
    from thrift_agent import relistcycle
    b = s.get("relist_cycle.boost") if s is not None else None
    day = now.astimezone(_tz(s)).date()
    if isinstance(b, dict) and b.get("until"):
        try:
            day = max(day, datetime.fromisoformat(str(b["until"])).date())
        except ValueError:
            pass
    if s is not None and (first := s.get("imports.start")):
        try:
            day = max(day, datetime.fromisoformat(str(first)[:10]).date())
        except ValueError:
            pass
    _ = relistcycle
    return datetime(day.year, day.month, day.day, 14, 5, tzinfo=_tz(s))


def plan(s: Settings | None, db: DB, now: datetime | None = None) -> dict:
    """The plan as numbers: who goes where, the duplicates, eBay's month, the pace, the days, the first day's batch."""
    now = now or _now()
    def still(r) -> bool:                                # an item sold (her listing sold meanwhile) is no import
        it = db.item(r["item_id"]) if r["item_id"] else None
        return it is None or it["status"] in ("new", STATUS)
    ready = [r for r in rows(db, (READY,)) if still(r)]
    waiting = [r for r in rows(db, (FOUND, MADE)) if still(r)]
    every = [*ready, *waiting]
    on = crosslist.enabled(s) if s is not None else list(SITES)
    per_site = {mp: sum(1 for r in every if mp in on and left_out(r, mp) is None) for mp in SITES}
    adopted = {mp: [r for r in every if adopted_site(r, mp)] for mp in ADOPT}
    doubts = [(r, mp, left_out(r, mp)) for r in every for mp in SITES if left_out(r, mp)]
    n = per_day(s, db)
    days = -(-len(every) // n) if every else 0
    first = _start_day(s, now)
    last = first + timedelta(days=max(0, days - 1))
    ebay = ebay_plan(s, db, per_site.get("ebay", 0), now)
    needs = [(r, note) for r in every for note in (data_of(r).get("notes") or [])]
    return {"total": len(every), "ready": len(ready), "per_site": per_site, "adopted": adopted, "doubts": doubts,
            "per_day": n, "days": days, "first": first, "last": last, "ebay": ebay, "needs": needs,
            "batch": every[:n], "left": rows(db, (LEFT,)), "skipped": rows(db, (SKIPPED,))}


def _day(t: datetime) -> str:
    return f"{t:%a} {t:%b} {t.day}"


def plan_messages(s: Settings | None, db: DB, now: datetime | None = None) -> list[str]:
    """The plan for the private chat, in messages under Telegram's limit: the counts, the duplicates, eBay's month,
    the pace and the days, what needs her, the first day's batch with each site's price, five examples of her text
    beside the agent's, and the words that start it."""
    p = plan(s, db, now)
    closet = db.conn.execute("SELECT detail FROM events WHERE kind='import_inventory' ORDER BY rowid DESC LIMIT 1"
                             ).fetchone()
    inv = loads(closet["detail"]) if closet is not None else {}
    lines = ["📥 Her own Poshmark listings → Depop, Vinted and eBay (WO73) — the plan. Nothing is posted until you "
             "reply “go”."]
    if inv:
        lines.append(f"Her closet, read to its end: {inv.get('total')} for sale — {inv.get('ours')} are the agent's, "
                     f"{inv.get('hers')} hers.")
    lines.append(f"To import: {p['total']} items — " + " · ".join(
        f"{crosslist.LABEL[mp]} {n}" for mp, n in p["per_site"].items()) + "; her Poshmark listings stay as they are "
                 "(title and description improved by one edit each), until their own day 30.")
    if p["left"]:
        lines.append("Left out: " + "; ".join(f"{_short(r['title'], 50)} ({r['why']})" for r in p["left"][:6]))
    dup_lines = []
    for mp, got in p["adopted"].items():
        for r in got:
            d = adopted_site(r, mp)
            dup_lines.append(f"• {_short(r['title'], 50)} — already on {crosslist.LABEL[mp]} by her (the same photo): "
                             f"her listing becomes the item's there, nothing posted twice {d['url']}")
    for r, mp, why in p["doubts"]:
        dup_lines.append(f"• {_short(r['title'], 50)} — {why}")
    dups = ("Duplicates of her own listings elsewhere (compared by title and photo):\n" + "\n".join(dup_lines)
            if dup_lines else "Duplicates of her own listings elsewhere (title and photo): none.")
    head, lines = lines, []
    e = p["ebay"]
    lines.append(f"eBay: {e['free']} free listings in {e['month']} — about {e['relists']} relists and {e['shares']} new "
                 f"shares expected, so {e['room']} left for imports: " + (
                     f"all {e['now']} fit." if not e["later"] else
                     f"{e['now']} go in {e['month']}, the other {e['later']} from {e['next']}-01 (eBay only; the "
                     "other sites don't wait)."))
    lines.append(f"Pace: {p['per_day']} a day on each site (25 a day, less 3 kept for her new shares and 10 for the "
                 f"day's relists), the oldest listings first, outside the quiet hours — from {_day(p['first'])} "
                 f"(after the relist speed-up), done {_day(p['last'])} ({p['days']} day{'s' if p['days'] != 1 else ''}"
                 ").")
    decided = (f"Decided by me ({len(p['needs'])}; nothing waits for her):\n" + "\n".join(
        f"• {_short(r['title'], 45)}: {note}" for r, note in p["needs"]) if p["needs"] else "Needs her: nothing.")
    first = [f"Day 1 ({_day(p['first'])}):"]
    for n, r in enumerate(p["batch"], 1):
        price = r["price"]
        sites = [mp for mp in SITES if left_out(r, mp) is None and mp in p["per_site"] and p["per_site"][mp]]
        first.append(f"{n}. {_short(r['title'], 60)} — Poshmark ${price:g} (hers) · " + " · ".join(
            f"{crosslist.LABEL[mp]} {_site_price(r, mp, price)}" for mp in sites) if price else
            f"{n}. {_short(r['title'], 60)}")
    examples = ["Her text → mine (5 examples):"]
    shown = [r for r in p["batch"] if r["item_id"] and r["state"] == READY]
    shown += [r for r in rows(db, (READY,)) if r not in shown]          # the first day's first, then the next ones
    for n, r in enumerate(shown[:5], 1):
        it = db.item(r["item_id"])
        posh = (loads(it["renders"]) or {}).get("poshmark") or {} if it is not None else {}
        rec = data_of(r)
        examples.append(f"{n}. HERS: “{_short(rec.get('title'), 80)}” — {_short(rec.get('description'), 260)}\n"
                        f"   MINE: “{_short(posh.get('title'), 80)}” — {_short(posh.get('description'), 420)}")
    words = ("Reply “go” to start · “skip <words of a title>” keeps an item out · “keep her text” keeps her wording on "
             "every item, “keep her text <words>” on one.")
    return pack(["\n".join(head), dups, "\n".join(lines), decided, "\n".join(first), "\n".join(examples), words])


MESSAGE_MAX = 3900          # under Telegram's 4,096 (a send is cut there: telegram.MAX_TEXT)


def pack(blocks: list[str], limit: int = MESSAGE_MAX) -> list[str]:
    """Blocks into messages under the limit, a blank line between two; a block longer than one message is split at
    its line breaks (live 2026-11-30: the plan's first block — 17 duplicates and the decisions — came to ~5,000
    characters, and Telegram would have cut it), a single line longer still at the limit."""
    pieces: list[str] = []
    for block in blocks:
        if len(block) <= limit:
            pieces.append(block)
            continue
        cur = ""
        for line in block.split("\n"):
            while len(line) > limit:
                pieces.append(line[:limit])
                line = line[limit:]
            if cur and len(cur) + 1 + len(line) > limit:
                pieces.append(cur)
                cur = ""
            cur = f"{cur}\n{line}" if cur else line
        if cur:
            pieces.append(cur)
    out, cur = [], ""
    for piece in pieces:
        if cur and len(cur) + 2 + len(piece) > limit:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n\n{piece}" if cur else piece
    if cur:
        out.append(cur)
    return out


def send_plan(s: Settings, db: DB, now: datetime | None = None) -> list[str]:
    msgs = plan_messages(s, db, now)
    p = plan(s, db, now)
    budget = {p["ebay"]["month"]: p["ebay"]["room"]}
    for m in msgs:
        notify.say(m)
    db.kv_set(PLAN_KEY, json.dumps({"at": _iso(now or _now()), "sent": True, "ebay": budget,
                                    "batch": [r["listing_id"] for r in p["batch"]]}))
    db.log(None, "import_plan_sent", {"messages": len(msgs), "total": p["total"], "ebay": budget})
    return msgs


# ---------------------------------------------------------------- her / his words

def command(text: str) -> tuple[str, str] | None:
    """("go", "") | ("skip", words) | ("keep", words) | ("listed" / "not_listed", words) for the private chat, else
    None."""
    if GO.match(text or ""):
        return "go", ""
    if (m := LISTED.match(text or "")) is not None:
        return ("not_listed" if m[1] else "listed"), m[2].strip()
    if (m := KEEP.match(text or "")) is not None:
        return "keep", m[1].strip()
    if (m := SKIP.match(text or "")) is not None:
        return "skip", m[1].strip()
    return None


def pending(db: DB) -> bool:
    """A plan was sent and imports still wait (or a doubt she was asked about is open): the words above are the
    imports'."""
    return bool(db.kv_get(PLAN_KEY)) and (bool(rows(db, WAITING)) or bool(db.kv_get(DOUBTS_ASKED) and open_doubts(db)))


def answer(s: Settings, db: DB, word: str, words: str, by: str = "chat", now: datetime | None = None) -> str:
    """Her / his word on the plan, applied; the answer to send back."""
    now = now or _now()
    if word == "go":
        if db.kv_get(GO_KEY):
            return "✓ The imports are on already — " + progress_text(s, db, now)
        db.kv_set(GO_KEY, json.dumps({"at": _iso(now), "by": by}))
        db.log(None, "import_go", {"by": by})
        why = started(s, db, now)
        when = ("now" if why is None else "as soon as the relist speed-up's relisting is finished"
                if "speed-up" in why else "on " + _day(_start_day(s, now)))
        return (f"✓ Go — the imports start {when}: up to {per_day(s, db)} a day on each site (today what room is "
                "left under each site's daily limit), the oldest first; one line here each evening.")
    if word == "skip":
        got = match(db, words)
        if not got:
            return "No import matches those words — reply “skip” with words from its title."
        for r in got:
            _set(db, r["listing_id"], state=SKIPPED, why="the owner said skip")
            if r["item_id"]:
                db.log(r["item_id"], "import_skipped", {"words": words})
        return "✓ Kept out (never imported): " + "; ".join(_short(r["title"], 60) for r in got)
    if word == "keep":
        got = rows(db, WAITING) if not words or words.lower() in ("all", "for all", "everywhere") else match(db, words)
        if not got:
            return "No import matches those words — reply “keep her text” with words from its title (or alone: all)."
        for r in got:
            _set(db, r["listing_id"], keep_text=1)
            if r["item_id"] and (it := db.item(r["item_id"])) is not None and it["status"] in (STATUS, "new"):
                rec = data_of(r)
                renders = loads(it["renders"]) or {}
                _her_text(renders, rec)
                db.set_item(r["item_id"], owner_title=rec.get("title"), renders=renders)
        return (f"✓ Her own wording stays on every site for {len(got)} item{'s' if len(got) != 1 else ''}"
                + ("" if len(got) > 3 else ": " + "; ".join(_short(r["title"], 60) for r in got)))
    if word in ("listed", "not_listed"):
        return resolve_doubt(s, db, words, listed=word == "listed", by=by, now=now)
    return "?"


# ---------------------------------------------------------------- the doubtful duplicates: her word
# (the owner, 2026-11-30: "Ask her in the private chat about the 3 Madewell items and the Billabong hat (already listed
# by her or not). Until she answers, keep them off those sites." — a doubt stays off its site, nothing else waits)

DOUBTS_ASKED = "import_doubts_asked"                   # kv {"at", "doubts": [[listing id, site], …]}
LISTED = re.compile(r"^\s*(not\s+)?listed\s+(.+?)\s*[.!]?\s*$", re.IGNORECASE | re.DOTALL)
OPEN_STATES = (FOUND, MADE, READY, QUEUED, LIVE, DONE)


def open_doubts(db: DB) -> list[tuple]:
    """(row, site, dup) for every doubtful duplicate not settled by her word."""
    return [(r, site, d) for r in rows(db, OPEN_STATES) for site, d in dups_of(r).items()
            if d.get("verdict") == "doubt"]


def doubts_question(db: DB) -> str | None:
    got = open_doubts(db)
    if not got:
        return None
    lines = ["❓ Already listed by her? Each of these stays off that site until she says — everything else goes ahead:"]
    for r, site, d in got:
        lines.append(f"• {_short(r['title'], 55)} — on {crosslist.LABEL.get(site, site)}: her “"
                     f"{_short(d.get('title'), 50)}” {d.get('url')}")
    lines.append("Reply “listed <words of the title>” (it's the same item: nothing posted twice there) or “not listed "
                 "<words>” (it goes up there too).")
    return "\n".join(lines)


def ask_doubts(s: Settings, db: DB, now: datetime | None = None) -> str | None:
    """ONE private message asking her about the doubtful duplicates (`thrift import --ask-doubts`)."""
    text = doubts_question(db)
    if text is None:
        return None
    notify.say(text)
    got = [[r["listing_id"], site] for r, site, _ in open_doubts(db)]
    db.kv_set(DOUBTS_ASKED, json.dumps({"at": _iso(now or _now()), "doubts": got}))
    db.log(None, "import_doubts_asked", {"doubts": got})
    return text


def resolve_doubt(s: Settings, db: DB, words: str, listed: bool, by: str = "chat",
                  now: datetime | None = None) -> str:
    """Her word on a doubtful duplicate: "listed" → it is the same item (Vinted: her listing becomes the item's;
    elsewhere it stays hers and the item stays off that site); "not listed" → it goes up there too. An item let in
    already is acted on at once (her Vinted listing adopted / that site queued)."""
    now = now or _now()
    got = [r for r in match(db, words, OPEN_STATES) if any(d.get("verdict") == "doubt" for d in dups_of(r).values())]
    if not got:
        return ("No doubtful import matches those words — reply “listed <words>” or “not listed <words>” with words "
                "from its title.")
    said = []
    for r in got:
        dups = dups_of(r)
        for site, d in dups.items():
            if d.get("verdict") != "doubt":
                continue
            d.update(verdict="sure" if listed else "cleared", by=by, at=_iso(now))
            said.append(f"{_short(r['title'], 50)} on {crosslist.LABEL.get(site, site)}")
            if r["state"] not in WAITING and r["item_id"]:            # let in already: now
                if listed and site in ADOPT and db.listing(r["item_id"], site) is None:
                    _adopt(s, db, r, site, d, now)
                elif not listed and site in crosslist.enabled(s):
                    crosslist.queue(s, db, r["item_id"], [site], why="import (WO73): not listed by her there")
        _set(db, r["listing_id"], dups=dups)
        db.log(r["item_id"], "import_doubt_settled", {"listed": listed, "by": by, "words": words})
    return (("✓ Hers already — nothing posted twice: " if listed else "✓ Not listed by her — it goes up there too: ")
            + "; ".join(said))


def _adopt(s: Settings, db: DB, row, site: str, d: dict, now: datetime) -> None:
    rec = data_of(row)
    db.upsert_listing(row["item_id"], site, status="posted", url=d["url"], listing_id=listing_id_from(site, d["url"]),
                      price=int(round(float(_money(d.get("price")) or rec.get("price") or 0))) or None,
                      posted_at=_iso(now), fields_json={"imported": row["listing_id"], "adopted": True,
                                                        "title": d.get("title"), "description": d.get("description")})
    if not row["keep_text"]:
        queue_text(db, row["item_id"], row, {site: d})


# ---------------------------------------------------------------- the owner's corrections before an import goes up

def fix(s: Settings, db: DB, words: str, brand: str | None = None, replace: str | None = None,
        now: datetime | None = None) -> str:
    """The owner's correction of ONE import not let in yet (`thrift import --fix <words> --brand B | --replace
    "old=>new"`; the owner, 2026-11-30: "Barley Mischka" → Badgley Mischka, "Turf" → MG): a brand → the item's brand
    (her Poshmark listing's brand field too, by ONE brand edit at its let-in), the item written again; a replacement →
    made in every site's title and description at once, and the title kept so (`owner_title`)."""
    got = match(db, words, WAITING)
    if len(got) != 1:
        return f"{len(got)} imports match “{words}” — give words that name exactly one."
    r = got[0]
    iid = r["item_id"]
    it = db.item(iid) if iid else None
    if it is None:
        return f"{_short(r['title'], 60)} has no item yet."
    rec = data_of(r)
    out = []
    if brand:
        db.set_item(iid, owner_brand=brand, **({"status": "new"} if it["status"] in (STATUS, "ready", "failed") else {}))
        rec["brand_fixed"] = brand
        _set(db, r["listing_id"], data=rec)
        db.log(iid, "import_fixed", {"brand": [it["owner_brand"], brand]})
        out.append(f"brand {brand} (written again; her Poshmark listing's brand too, at its turn)")
    if replace:
        old, _, new = replace.partition("=>")
        old, new = old.strip(), new.strip()
        renders = loads(db.item(iid)["renders"]) or {}
        n = 0
        for mp, rd in renders.items():
            if not isinstance(rd, dict):
                continue
            for k in ("title", "description"):
                if isinstance(rd.get(k), str) and re.search(re.escape(old), rd[k], re.IGNORECASE):
                    rd[k] = re.sub(re.escape(old), new, rd[k], flags=re.IGNORECASE)
                    n += 1
        if not old or not n:
            return f"“{old}” isn't in {_short(r['title'], 60)}'s text."
        title = (renders.get("poshmark") or {}).get("title")
        db.set_item(iid, renders=renders, **({"owner_title": title} if title else {}))
        db.log(iid, "import_fixed", {"replace": [old, new], "fields": n})
        out.append(f"“{old}” → “{new}” in {n} field{'s' if n != 1 else ''}")
    return f"✓ {_short(r['title'], 60)}: " + "; ".join(out) if out else "Nothing to change."


def status_lines(db: DB) -> list[str]:
    out = []
    for r in rows(db):
        d = dups_of(r)
        dup = ",".join(f"{site}:{v.get('verdict')}" for site, v in d.items())
        out.append(f"{r['listing_id'][:10]} {r['state']:<8} ${r['price'] or 0:<5g} {str(r['listed_at'] or '')[:10]} "
                   f"{_short(r['title'], 50)}" + (f" · dup {dup}" if dup else "") + (f" · {r['why']}" if r["why"] else ""))
    return out


# ---------------------------------------------------------------- the rush's hourly line (the owner, 2026-11-30)

RUSH_EVERY = timedelta(hours=1)


def rush_text(s: Settings, db: DB, now: datetime | None = None) -> str:
    """"📥 Imported N of 44 · Depop n/43 · Vinted n/28 · eBay n/44 (from midnight) · Poshmark text n/44 · waiting: …"
    — N: imports up on at least one new site; each site's count of its own new listings up / the imports it takes
    (Vinted's adopted ones aside); Poshmark: her listings whose text edit is saved."""
    now = now or _now()
    open_ = [r for r in rows(db) if r["state"] not in (SKIPPED, LEFT)]
    up = sum(1 for r in open_ if r["state"] in (LIVE, DONE))
    parts, waits = [], []
    for mp in SITES:
        if mp not in crosslist.enabled(s):
            continue
        want = [r for r in open_ if mp in targets(s, db, r) or mp in late_sites(db, r["item_id"] or "")]
        got = [r for r in want if r["item_id"] and (x := db.listing(r["item_id"], mp)) is not None
               and x["status"] == "posted"]
        early = mp == "ebay" and (er := ebay_room(s, db, now)) is not None and er <= 0 and any(
            r["state"] in (QUEUED, LIVE, DONE) for r in open_)
        parts.append(f"{crosslist.LABEL[mp]} {len(got)}/{len(want)}" + (" (from midnight)" if early else ""))
        queued = sum(1 for r in want if r["item_id"] and (x := db.listing(r["item_id"], mp)) is not None
                     and x["status"] in ("queued", "posting"))
        failed = sum(1 for r in want if r["item_id"] and (x := db.listing(r["item_id"], mp)) is not None
                     and x["status"] == "failed")
        bits = []
        if queued:
            bits.append(f"{queued} in line")
        if failed:
            bits.append(f"{failed} to try again")
        if crosslist.blocked(db, mp):
            bits.append("paused")
        elif crosslist.capped(s, db, mp) and queued:
            bits.append("today's cap reached — after midnight")
        if bits:
            waits.append(f"{crosslist.LABEL[mp]} " + ", ".join(bits))
    texts = [r for r in open_ if not r["keep_text"]]
    done = 0
    for r in texts:
        if r["item_id"] and db.conn.execute("SELECT 1 FROM listing_edits WHERE item_id=? AND marketplace='poshmark' AND "
                                            "kind='text' AND status='done'", (r["item_id"],)).fetchone():
            done += 1
    parts.append(f"Poshmark text {done}/{len(texts)}")
    if (n := sum(1 for r in open_ if r["state"] in WAITING)):
        waits.append(f"{n} not let in yet" + (f" ({why})" if (why := started(s, db, now)) else ""))
    if (doubts := open_doubts(db)):
        waits.append(f"{len(doubts)} doubtful duplicate{'s' if len(doubts) != 1 else ''} until her answer")
    return f"📥 Imported {up} of {len(open_)} · " + " · ".join(parts) + (
        " · waiting: " + " · ".join(waits) if waits else " · all up ✓")


def rush_progress(s: Settings, db: DB, now: datetime | None = None) -> str | None:
    """While the rush runs and the imports have started: the line at once, then every hour, and ONE last line when
    every import is up (or the rush's end)."""
    now = now or _now()
    r = s.get("imports.rush") if s is not None else None
    if not isinstance(r, dict) or not db.kv_get(GO_KEY) or not any(
            x["state"] in (QUEUED, LIVE, DONE) for x in rows(db)):
        return None
    st = loads(db.kv_get(RUSH_SAID)) or {}
    st = st if isinstance(st, dict) else {}
    if st.get("done"):
        return None
    on = rush(s, db, now) is not None
    last = _t(st.get("at"))
    if on and last is not None and now - last < RUSH_EVERY:
        return None
    text = rush_text(s, db, now)
    db.kv_set(RUSH_SAID, json.dumps({"at": _iso(now), "done": _iso(now) if not on else None}))
    db.log(None, "import_rush_progress", {"text": text[:500]})
    notify.say(text)
    return text
