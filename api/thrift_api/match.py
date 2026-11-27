"""Which of our items a sale is (WO33), never a guess:

1. the SKU — our item id (i_261001_abc123), which the Depop listing carries — or the listing's own address / id
   against `listings` (any status: an exact id is unambiguous);
2. else the title on the same marketplace: lowercase letters-and-digits words, difflib ratio ≥ 0.9 against the items'
   titles, among that marketplace's posted listings first, then among its delisted / sold ones (a buyer who paid while
   the take-down was under way must still make a "Sold twice"); a title the email cut short ("…") is compared with
   the same length of ours;
3. else no item: unmatched. Two different items equally close is also unmatched.

WO57: an eBay sale is ours by rule 1 only (the SKU, or the listing id the mirror holds) — never by its title.

WO71 (the owner, 2026-11-27: an item unsold after 30 days is deleted on every site and posted again as a new listing):
the Mac's row passes posted (listing A) → queued (no address) → posted (listing B), and /sync overwrites A. A sale of A
— it sold seconds before its delete, its email or order came minutes later — must still find the item: /sync keeps
the addresses a row held before (`listings.former`, core.sync) and rule 1 reads them when no row holds the id now;
rule 2 takes a row that was live under an earlier listing with the delisted ones; a SKU "<item id>-r<n>" (a listing
posted again: Depop refuses the same SKU twice) is its item's."""
from __future__ import annotations

import json
import re
from difflib import SequenceMatcher

from .db import Database
from .emails import listing_id_from_url

THRESHOLD = 0.9
LIVE = ("posted",)
WAS_LIVE = ("delisting", "delisted", "sold")
# WO71: … and a row of any status that held a listing before (mid-relist: queued, its old listing deleted moments ago)
HAD_A_LISTING = "COALESCE(l.former, '') <> ''"
RELISTED_SKU = re.compile(r"-r\d+$")      # "<item id>-r<n>": the SKU of a listing posted again (the Mac's relist)
FORMER_KEPT = 12                          # the earlier listings remembered per row (the newest ones)


def norm_title(text: object) -> str:
    """"Lacoste Tee — White, size M!" → "lacoste tee white size m"."""
    return " ".join(re.findall(r"[a-z0-9]+", str(text or "").lower()))


def similarity(seen: object, ours: object) -> float:
    """difflib's ratio of the two normalised titles; a `seen` title ending in an ellipsis is compared with as much of
    `ours` as it has."""
    a, b = norm_title(seen), norm_title(ours)
    if not a or not b:
        return 0.0
    if str(seen).rstrip().endswith(("…", "...")) and len(b) > len(a):
        b = b[:len(a)]
    return SequenceMatcher(None, a, b).ratio()


def best(title: object, candidates: list[tuple[str, object]]) -> tuple[str | None, bool]:
    """The one key whose text is closest to `title` at ≥ THRESHOLD: (key, False); (None, True) when two different keys
    are equally close; (None, False) when none is close enough."""
    scored = [(similarity(title, text), key) for key, text in candidates]
    good = [(score, key) for score, key in scored if score >= THRESHOLD]
    if not good:
        return None, False
    top = max(score for score, _ in good)
    keys = {key for score, key in good if top - score < 1e-9}
    return (keys.pop(), False) if len(keys) == 1 else (None, True)


def base_sku(sku: object) -> str:
    """"i_261001_abc123-r2" → "i_261001_abc123" (WO71: a listing posted again carries its item's id with "-r<n>");
    any other SKU as it is."""
    return RELISTED_SKU.sub("", str(sku or "").strip())


def item_for_sku(db: Database, sku: str | None) -> str | None:
    if not sku:
        return None
    for wanted in dict.fromkeys((sku, base_sku(sku))):       # as written first, then without a relist's "-r<n>"
        if not wanted:
            continue
        row = db.one("SELECT id FROM items WHERE id = ?", (wanted,)) or \
            db.one("SELECT item_id AS id FROM listings WHERE item_id = ? OR sku = ? ORDER BY item_id LIMIT 1",
                   (wanted, wanted))
        if row:
            return row["id"]
    return None


def listing_ids(marketplace: str, listing_id: object = None, url: object = None) -> set[str]:
    """What names one listing: its stored id and the id in its stored address, lower-cased."""
    return {str(x).lower() for x in (listing_id, listing_id_from_url(marketplace, url if isinstance(url, str) else None))
            if x}


def former(raw: object) -> list[dict]:
    """`listings.former` read: [{"listing_id", "url", "until"}] — the listings a row held before (WO71); [] for
    anything else."""
    try:
        value = json.loads(raw) if isinstance(raw, str) and raw else []
    except ValueError:
        return []
    return [entry for entry in value if isinstance(entry, dict)] if isinstance(value, list) else []


def former_ids(marketplace: str, raw: object) -> set[str]:
    """The ids of every listing the row held before."""
    ids: set[str] = set()
    for entry in former(raw):
        ids |= listing_ids(marketplace, entry.get("listing_id"), entry.get("url"))
    return ids


def item_for_listing(db: Database, marketplace: str, listing_id: str | None = None,
                     listing_url: str | None = None) -> str | None:
    """The item whose listing on `marketplace` has this id (the stored id, or the id in the stored address). WO71: when
    no row holds it now, the item whose row held it BEFORE (a listing deleted for its relist) — a listing live now
    always wins over an old one of the same name."""
    wanted = listing_ids(marketplace, listing_id, listing_url)
    if not wanted:
        return None
    now, before = set(), set()
    for row in db.query("SELECT item_id, listing_id, url, former FROM listings WHERE marketplace = ?", (marketplace,)):
        if listing_ids(marketplace, row["listing_id"], row["url"]) & wanted:
            now.add(row["item_id"])
        elif row["former"] and former_ids(marketplace, row["former"]) & wanted:
            before.add(row["item_id"])
    found = now or before
    return found.pop() if len(found) == 1 else None


def item_for_title(db: Database, marketplace: str, title: str | None) -> str | None:
    if not norm_title(title):
        return None
    for statuses, also in ((LIVE, ""), (WAS_LIVE, f" OR {HAD_A_LISTING}")):
        marks = ", ".join("?" * len(statuses))
        rows = db.query("SELECT l.item_id, i.title FROM listings l JOIN items i ON i.id = l.item_id "
                        f"WHERE l.marketplace = ? AND (l.status IN ({marks}){also})", (marketplace, *statuses))
        item, ambiguous = best(title, [(row["item_id"], row["title"]) for row in rows])
        if item or ambiguous:
            return item
    return None


WORDS_SHARE = 0.6           # WO53 §6: the share of the sale's title words an item's title must hold (with its price)


def _words(text: object) -> set[str]:
    return {w for w in norm_title(text).split() if len(w) > 2 or w.isdigit()}


def item_for_words_and_price(db: Database, marketplace: str, title: str | None, price) -> str | None:
    """WO53 §6: our records checked by the agent itself, never the owner — the one item listed (or once listed) on
    `marketplace` whose title holds most of the sale's title words AND whose price is the sale's (whole dollars); two
    such → none (never a guess)."""
    want = _words(title)
    try:
        sold = round(float(price)) if price not in (None, "") else None
    except (TypeError, ValueError):
        sold = None
    if not want or sold is None:
        return None
    found = set()
    for row in db.query("SELECT l.item_id, l.price AS lprice, i.title, i.price AS iprice FROM listings l JOIN items i "
                        "ON i.id = l.item_id WHERE l.marketplace = ? AND (l.status IN ('posted', 'delisting', 'delisted', "
                        f"'sold') OR {HAD_A_LISTING})", (marketplace,)):
        theirs = _words(row["title"])
        prices = {round(float(p)) for p in (row["lprice"], row["iprice"]) if p not in (None, "")}
        if theirs and len(want & theirs) / len(want) >= WORDS_SHARE and sold in prices:
            found.add(row["item_id"])
    return found.pop() if len(found) == 1 else None


def match_sale(db: Database, marketplace: str, parsed: dict) -> tuple[str | None, str | None]:
    """(item id, how: "sku" | "listing" | "title" | "words and price") or (None, None) — see the module."""
    item = item_for_sku(db, parsed.get("sku"))
    if item:
        return item, "sku"
    item = item_for_listing(db, marketplace, parsed.get("listing_id"), parsed.get("listing_url"))
    if item:
        return item, "listing"
    if marketplace == "ebay":
        # WO57: on eBay only the SKU (our item id) or the listing's own id says a sale is ours — she lists there by
        # hand too, and a title of hers that reads like one of ours is never taken for it
        return None, None
    item = item_for_title(db, marketplace, parsed.get("title"))
    if item:
        return item, "title"
    item = item_for_words_and_price(db, marketplace, parsed.get("title"), parsed.get("price"))
    return (item, "words and price") if item else (None, None)
