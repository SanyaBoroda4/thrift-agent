"""The sites' own order statuses (WO38). None of the three sites emails the seller when an order ships: the Mac reads
each site's sold orders (read only, a few times a day) and sends them here, `POST /orders`
{"marketplace", "swept_at", "orders": [{"order_id", "status", "status_text", "title", "price", "sold_at",
"listing_id", "listing_url", "sku", "shipped_at", "delivered_at", "completed_at"}]} — no buyer data: the Mac never
sends any and nothing here would keep it.

Each order is kept in `orders` (marketplace, order id, its sale and item, the site's status and its words, and the
first time each status was seen) and becomes the same events the emails give, keyed by the site's order id
("mac:order:<site>:<order id>:<KIND>", so twice is once, like an email processed twice): SHIPPED, DELIVERED and
COMPLETED are recorded QUIETLY (no message: the owner shipped it, she knows); CANCELLED is said as a cancellation
email's is. An order our records lack (its sale email was missed) is recorded once as a SALE by its order id
("mac:order:<site>:<order id>") — the usual path: take-downs elsewhere, one 💰 line — when it is recent and not a
finished one from before going live (those are history, left alone); a cancelled one never.

A sale is found by the order id, then the item (our SKU, the listing), then the title (and the sale within 3 days of
the order), then — Depop, whose emails name no order — the one sale on that site without an order id sold within 3
days (whatever its state: the delivered email may have closed it). When more than one could be it, the order is tied
to none and nothing new is recorded: never a guess, never a second row of one sale — and ONE private line names them.

WO65 (live 2026-11-11, the 9 PM list showed shipped and cancelled sales): Depop's receipts carry no title, and three
Depop sales without an order id sold within 3 days of each other, so none of the three orders was tied — a title-less
order now goes to the one candidate sold within CLOSE (30 minutes) of it (the receipt and its sale email were 8–12
seconds apart). A sale recorded twice — Vinted's "You sold" email, and its label email six days later (beyond the
email pair's 3 days), the order tied to the label's row — is folded together once the order is tied: the twin (same
site, same title, no order id, sold within CLOSE of the ORDER) is kept as 'merged' (`fold_twin`).

WO71 (an item unsold after 30 days is deleted everywhere and posted again as a new listing): an order may name the
listing the item's row held BEFORE its relist — the item is found by it all the same (match.item_for_listing), a SKU
"<item id>-r<n>" is its item's, and the listing an order names is kept on a sale whose email named none
(`note_listing`): when it was the old one that sold, the new one comes down with the other sites'.

WO72 (the owner, 2026-11-29: "agent needs to see each platform sold orders and open chats to see if it was shipped";
live: Vinted's sold orders answered 404 from Nov 22, and for a week no Vinted sale was seen shipped): every open sale's
status comes from its site two ways — the site's sold orders (a sweep, as above; eBay: ebay.read_orders) and, when that
didn't settle it, the sale's OWN page (Vinted's transaction or its chat, Depop's sold item, Poshmark's order page — read
by the Mac; eBay's order by API, read here: ebay.read_open_sales). The Mac sends those as a body `"per_sale": true`;
any entry may carry `via` (orders | transaction | chat | order page — "orders" when absent), `read_at` (when it was
read; the body's swept_at when absent) and `sale_id` (ours, from GET /sales?state=unsettled). With a sale_id the entry
is THAT sale's — never a guess, never another sale's (an unknown one: "skipped: unknown sale") — and its order id may
be absent: the read then goes in the order row the sale has (its order id, else the row a sweep tied to it), else in
one of its own, "#<sale id>" (`own_row`). A per-sale entry follows every rule of a sweep's order but one: it never
records a new sale (no tie: skipped). A per-sale body never touches `orders:<site>` (that heartbeat means "the site's
sold orders were read"); it keeps `sale_reads:<site>` ({"sales": the sales read, "at"}).
Every read tied to a sale is its last status read, whatever it shows — a "still to ship" read today counts as read
today (`note_read`: status_seen, status_read_at, status_via — "api" for eBay's own reads) — and the read that takes a
sale off the 9 PM list keeps `status_moved` (the list's "✓ … — shipped (Vinted, the sale's own page, 6:10 PM)")."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from . import core, match, util
from .db import Database
from .util import BadRequest, iso, parse_time

STATUSES = ("to_ship", "awaiting_scan", "shipped", "delivered", "completed", "cancelled", "returned")
# WO66: "awaiting_scan" — the seller's label is printed and the parcel handed over, no carrier scan yet (Poshmark's
# unit "seller_shipped" with "Shipping Label Created"): not to ship (off the 9 PM list's to-ship groups, no reminder),
# not on its way either (no SHIPPED, the sale stays open) — the first scan moves it on
WAITING = "awaiting_scan"
ON_ITS_WAY = ("shipped", "delivered", "completed")             # the site shows it left: no shipping reminder
OFF_LIST = (*ON_ITS_WAY, "cancelled", "returned")              # WO72: a read showing one of these: off the 9 PM list
CLOSED = ("cancelled", "double_sale", "done", "merged")        # a sale in one of these is on no list
VIAS = ("orders", "transaction", "chat", "order page")         # WO72: how the Mac read a status (orders: the sold list)
PER_SALE = ("transaction", "chat", "order page")               # … of those, the sale's own page
API = "api"                                                    # … and thrift-api's own reads of eBay's orders
SALE_READS = "sale_reads:"                                     # heartbeats: + site — the Mac's reads of each sale's own
OWN_ROW = "#"                                                  # the order row of a per-sale read naming no order: + sale id
EVENTS = {"shipped": "SHIPPED", "delivered": "DELIVERED", "completed": "COMPLETED", "cancelled": "CANCELLED"}
PREFIX = "mac:order:"
MAX_ORDERS = 200
RECENT = timedelta(days=45)        # an order our records lack is recorded only if sold this recently
NEAR = timedelta(days=3)           # a sale and an order this close in time can be the same one
CLOSE = timedelta(minutes=30)      # WO65: a sale and an order this close are the same one when nothing else is
DOUBT = "order_doubt:"             # settings: an order that could be several sales, said once
FIELDS = ("order_id", "status", "status_text", "title", "price", "sold_at", "listing_id", "listing_url", "sku",
          "shipped_at", "delivered_at", "completed_at",
          "ship_by",                # WO57: the day the site itself says to ship by ("YYYY-MM-DD"; eBay's orders give it)
          "label_at",               # WO66: when the site's label was made (an "awaiting_scan" order)
          "pay_ref",                # WO68: eBay's "<item>-<transaction>" — the unpaid order this paid one was
          "via", "read_at", "sale_id")    # WO72: how and when the status was read, and our sale it is (see the module)


def report(db: Database, body: dict, now: datetime | None = None, mode: str | None = None) -> dict:
    """One site's sweep: every order recorded and acted on (see the module); the site's last sweep in `heartbeats`
    ("orders:<site>") — WO72: a body `"per_sale": true` is the Mac's reads of each sale's own page instead
    ("sale_reads:<site>"). {"marketplace", "orders", "results": [{order_id, status, sale_id, action}]}."""
    now, mode = core._clock(now), mode or util.mode()
    if not isinstance(body, dict):
        raise BadRequest("the body must be a JSON object")
    mp = core._text(body.get("marketplace")).strip().lower()
    if mp not in core._sites(db):
        raise BadRequest("marketplace is poshmark, depop or vinted")
    raw = body.get("orders")
    if not isinstance(raw, list) or len(raw) > MAX_ORDERS:
        raise BadRequest(f"orders is a list of at most {MAX_ORDERS}")
    seen_at = min(parse_time(body.get("swept_at")) or now, now)
    results = sweep(db, mp, raw, seen_at, now, mode, per_sale=body.get("per_sale") is True)
    return {"marketplace": mp, "orders": len(results), "results": results}


def sweep(db: Database, mp: str, raw: list, seen_at: datetime, now: datetime, mode: str, per_sale: bool = False,
          via: str = "orders") -> list[dict]:
    """The orders of one read, each recorded and acted on — the Mac's report of a site's sold orders, and (WO57)
    thrift-api's own read of eBay's (ebay.read_orders, `via` "api") — and the site's last sweep kept ("orders:<site>");
    WO72, `per_sale`: reads of each sale's own page (the Mac's; eBay's orders one by one, ebay.read_open_sales) — never
    a new sale, and "sale_reads:<site>" ({"sales": the sales read, "at"}) instead. [results]"""
    results = []
    for entry in raw:
        order = clean(entry, seen_at, now, via)
        if order is None:
            results.append({"order_id": None, "action": "skipped: no order id or no known status"})
            continue
        results.append(one(db, mp, order, order["read_at"], now, mode, per_sale))
    if per_sale:
        read = {r["sale_id"] for r in results if r.get("sale_id")}
        core.heartbeat(db, f"{SALE_READS}{mp}", {"sales": len(read), "at": iso(seen_at)}, now, mode)
    else:
        core.heartbeat(db, f"orders:{mp}", {"orders": len(results), "at": iso(seen_at)}, now, mode)
    return results


def clean(entry: object, seen_at: datetime | None = None, now: datetime | None = None,
          via: str = "orders") -> dict | None:
    """The fields of one order the Mac sent, as text / number / time; None without a known status, or without an order
    id — WO72: and without a sale id. `via`: how it was read (the entry's own word when it is one of VIAS, else
    `via`); `read_at`: when (the entry's own, never later than `now`; else `seen_at`)."""
    if not isinstance(entry, dict):
        return None
    order = {k: entry.get(k) for k in FIELDS}
    order["order_id"] = core._text(order["order_id"]).strip()[:64]
    if order["order_id"].startswith(OWN_ROW):
        order["order_id"] = ""                    # WO72: our own rows' mark is never a site's order id
    order["status"] = core._text(order["status"]).strip().lower()
    order["sale_id"] = core._text(order["sale_id"]).strip()[:64] or None
    if order["status"] not in STATUSES or not (order["order_id"] or order["sale_id"]):
        return None
    said = core._text(order["via"]).strip().lower()
    order["via"] = said if said in VIAS else via
    read = parse_time(order["read_at"])
    order["read_at"] = (min(read, now) if now is not None else read) if read is not None else seen_at
    for key in ("status_text", "title", "listing_id", "listing_url", "sku", "pay_ref"):
        order[key] = core._text(order[key]).strip()[:300] or None
    order["price"] = util.number(order["price"])
    for key in ("sold_at", "shipped_at", "delivered_at", "completed_at", "label_at"):
        order[key] = parse_time(order[key])
    try:
        order["ship_by"] = date.fromisoformat(str(order["ship_by"])[:10]) if order["ship_by"] else None
    except ValueError:
        order["ship_by"] = None
    return order


def one(db: Database, mp: str, order: dict, seen_at: datetime, now: datetime, mode: str,
        per_sale: bool = False) -> dict:
    """One order recorded and acted on; its messages go once the transaction has committed."""
    out = core.Outbox(now, mode)
    try:
        return _one(db, mp, order, seen_at, now, mode, out, per_sale)
    finally:
        out.flush()


def _answer(order: dict, sale_id: str | None, action: str) -> dict:
    return {"order_id": order["order_id"] or None, "status": order["status"], "sale_id": sale_id, "action": action}


def _one(db: Database, mp: str, order: dict, seen_at: datetime, now: datetime, mode: str, out: core.Outbox,
         per_sale: bool = False) -> dict:
    named = order["order_id"] or None                 # WO72: the order id the entry named (a per-sale read may name none)
    with db.tx():
        if order["sale_id"]:
            sale, doubt = tied(db, mp, order["sale_id"]), False       # WO72: that sale, or none — never a guess
            if sale is None:
                return _answer(order, None, "skipped: unknown sale")
        else:
            sale, doubt = find_sale(db, mp, order)
        action = "linked"
        if sale is None and doubt:
            keep(db, mp, order, None, seen_at)
            say_doubt(db, mp, order, doubt if isinstance(doubt, list) else [], out)
            return _answer(order, None, "left alone (it could be one of several sales)")
        if sale is None:
            if per_sale:                              # WO72: a read of one sale's own page never records a new sale
                return _answer(order, None, "skipped: no sale to tie it to")
            if not qualifies(db, order, now):
                keep(db, mp, order, None, seen_at)
                return _answer(order, None, "left alone (finished before going live, or cancelled)")
            sale = record_sale(db, mp, order, now, mode, out)
            action = "recorded"
        elif named and sale["order_id"] in (None, "") and not db.one(
                "SELECT id FROM sales WHERE marketplace = ? AND order_id = ? AND id <> ?",
                (mp, named, sale["id"])):
            db.execute("UPDATE sales SET order_id = ? WHERE id = ?", (named, sale["id"]))
        if not named:
            order = {**order, "order_id": own_row(db, mp, sale)}
        listed = action == "linked" and on_list(db, sale)            # WO72: on the 9 PM list before this read
        if action == "linked" and order["ship_by"] is not None:       # WO57: the site's own ship-by day wins
            core._fill_sale(db, sale, {"ship_by_stated": order["ship_by"]})
        if action == "linked":
            note_listing(db, mp, order, sale)                         # WO71: which of the item's listings sold
        if mp == util.EBAY and sale.get("payment") == "unpaid" and order["status"] != "cancelled":
            # WO68: eBay's Fulfillment API shows only paid orders — this one was unpaid: paid now, the notes and the
            # cancel stop, "✅ Paid on eBay: … — ship by …" (eBay's own day)
            from . import unpaid
            if unpaid.mark_paid(db, sale, seen_at, order["ship_by"], out, mode):
                action += ", paid"
        keep(db, mp, order, sale, seen_at)
        if named and (twin := fold_twin(db, mp, order, sale)):       # a twin is folded only by the order it names
            action += f", its twin {twin} folded in"
        changed = transition(db, mp, order, sale, seen_at, now, mode, out)
        if sale.get("item_id") and order["status"] != "cancelled":
            # WO40: a sold order the site shows — the item must be down everywhere else: the take-downs it lacks made,
            # one left to the owner handed to the Mac once more
            if made := core.ensure_takedowns(db, sale["item_id"], now, mode, reopen=True):
                changed = ", ".join(filter(None, [changed, "take-downs: " + ", ".join(t["marketplace"] for t in made)]))
        note_read(db, sale["id"], order["status"], order["via"], seen_at, listed)
    out.flush()
    core._ebay_kick(db, now, mode)            # WO57: an eBay take-down made here is done by thrift-api itself, at once
    return {"order_id": named, "status": order["status"], "sale_id": sale["id"],
            "action": f"{action}{', ' + changed if changed else ''}"}


def tied(db: Database, mp: str, sale_id: str) -> dict | None:
    """WO72: the sale a per-sale read names (GET /sales?state=unsettled gave the Mac its id) — on this site, not merged."""
    return db.one("SELECT * FROM sales WHERE id = ? AND marketplace = ? AND status <> 'merged'", (sale_id, mp))


def own_row(db: Database, mp: str, sale: dict) -> str:
    """WO72: the order row a read that names no order goes in — the sale's own order id, else the row a sweep tied to
    it (the last seen), else one of its own: "#<sale id>" (never a site's order id, never in an order page's address),
    so the reminders, the 9 PM list and the dashboard read it as they read every order row."""
    if sale.get("order_id"):
        return str(sale["order_id"])
    row = db.one("SELECT order_id FROM orders WHERE marketplace = ? AND sale_id = ? ORDER BY last_seen DESC LIMIT 1",
                 (mp, sale["id"]))
    return row["order_id"] if row else f"{OWN_ROW}{sale['id']}"


def on_list(db: Database, sale: dict) -> bool:
    """WO72: the sale is on the 9 PM list (a package, its 📮 or its ⏳ block): not shipped, not closed, and no read of
    its site has shown it gone (on its way, delivered, completed, cancelled, returned)."""
    if sale.get("shipped_at") or sale.get("status") in CLOSED or (sale.get("status_seen") or "") in OFF_LIST:
        return False
    marks = ", ".join("?" * len(OFF_LIST))
    return db.one(f"SELECT 1 AS n FROM orders WHERE sale_id = ? AND status IN ({marks}) LIMIT 1",
                  (sale["id"], *OFF_LIST)) is None


def note_read(db: Database, sale_id: str, status: str, via: str, at: datetime, listed: bool = False) -> None:
    """WO72: a read of the sale's status by its site, whatever it showed — the sale's last status read (status_seen,
    status_read_at, status_via; a read older than the one kept never replaces it). `listed`: the sale was on the 9 PM
    list before this read, and it shows it gone (OFF_LIST) — that move is kept (status_moved: the list's "✓" line)."""
    when = iso(at)
    db.execute("UPDATE sales SET status_seen = ?, status_read_at = ?, status_via = ? WHERE id = ? AND "
               "(status_read_at IS NULL OR status_read_at <= ?)", (status, when, via, sale_id, when))
    if listed and status in OFF_LIST:
        db.execute("UPDATE sales SET status_moved = ? WHERE id = ?",
                   (json.dumps({"status": status, "via": via, "at": when}, sort_keys=True), sale_id))


def sale_reads(db: Database) -> dict[str, datetime]:
    """WO72: each site's last read of a sale's own page — the Mac's (or eBay's orders one by one, here): the later of
    its `sale_reads:<site>` heartbeat when that read any sale, and the last status read of its sales by a per-sale
    way (`PER_SALE`). {site: when}."""
    out: dict[str, datetime] = {}

    def later(site: str, at: datetime | None) -> None:
        if at is not None and (site not in out or at > out[site]):
            out[site] = at
    for row in db.query("SELECT source, info FROM heartbeats WHERE source LIKE ?", (f"{SALE_READS}%",)):
        info = core._loads(row["info"]) or {}
        n = info.get("sales")
        if isinstance(n, int) and not isinstance(n, bool) and n > 0:
            later(row["source"].split(":", 1)[1], parse_time(info.get("at")))
    marks = ", ".join("?" * len(PER_SALE))
    for row in db.query(f"SELECT marketplace, MAX(status_read_at) AS at FROM sales WHERE status_via IN ({marks}) "
                        "GROUP BY marketplace", PER_SALE):
        later(row["marketplace"], parse_time(row["at"]))
    return out


def note_listing(db: Database, mp: str, order: dict, sale: dict) -> bool:
    """WO71: the order names the listing that sold and the sale's email named none (Poshmark's gives a title only) —
    kept on the sale when it is one the item's row on this site holds or held before: after a relist that says WHICH of
    its two listings sold, and when it was the old one the take-downs that follow take the new one down too
    (core._posted_again). An id our records never held (Depop's receipts give its own product number) is left out."""
    named = str(order.get("listing_id") or "").strip()
    if not named or sale.get("listing_id") or not sale.get("item_id"):
        return False
    row = db.one("SELECT listing_id, url, former FROM listings WHERE item_id = ? AND marketplace = ?",
                 (sale["item_id"], mp))
    if row is None or named.lower() not in (match.listing_ids(mp, row["listing_id"], row["url"])
                                            | match.former_ids(mp, row["former"])):
        return False
    return bool(db.execute("UPDATE sales SET listing_id = ? WHERE id = ? AND (listing_id IS NULL OR listing_id = '')",
                           (named, sale["id"])))


def find_sale(db: Database, mp: str, order: dict) -> tuple[dict | None, bool | list]:
    """(the sale this order is, False) — see the module; (None, the sales it could be — truthy) when more than one
    could be it; (None, False) when none is."""
    row = db.one("SELECT * FROM sales WHERE marketplace = ? AND order_id = ? AND status <> 'merged' "
                 "ORDER BY created_at LIMIT 1", (mp, order["order_id"]))
    if row:
        return row, False
    if mp == util.EBAY and order.get("pay_ref"):
        # WO68: the order eBay showed unpaid (GetOrders: "<item>-<transaction>"), paid now — the same sale, however long
        # it took: never a second row
        row = db.one("SELECT * FROM sales WHERE marketplace = ? AND pay_ref = ? AND status <> 'merged' "
                     "ORDER BY created_at LIMIT 1", (mp, order["pay_ref"]))
        if row:
            return row, False
    item = match.item_for_sku(db, order["sku"]) or match.item_for_listing(db, mp, order["listing_id"],
                                                                           order["listing_url"])
    if item:
        rows = [r for r in db.query("SELECT * FROM sales WHERE marketplace = ? AND item_id = ? AND status <> 'merged' "
                                    "ORDER BY sold_at DESC", (mp, item)) if _near(r, order) and _free(r, order)]
        if len(rows) == 1:
            return rows[0], False
        if len(rows) > 1:
            return None, _doubts(rows)
    if mp == util.EBAY:
        return None, False        # WO57: an eBay order is tied by its id, the SKU or the listing id only — never a title
    rows = [r for r in db.query("SELECT s.*, i.title AS item_title FROM sales s LEFT JOIN items i ON i.id = s.item_id "
                                "WHERE s.marketplace = ? AND s.status <> 'merged'", (mp,))
            if _near(r, order) and _free(r, order)]
    if order["title"]:
        candidates = [(r["id"], text) for r in rows for text in (r["title_seen"], r["item_title"]) if text]
        sale_id, ambiguous = match.best(order["title"], candidates)
        if sale_id and not ambiguous:
            return {k: v for k, v in next(r for r in rows if r["id"] == sale_id).items() if k != "item_title"}, False
        if ambiguous:                    # WO65: two of the same title is never a guess, however close in time
            return None, _doubts([r for r in rows if any(match.best(order["title"], [(r["id"], t)])[0]
                                                         for t in (r["title_seen"], r["item_title"]) if t)] or rows)
    # Depop's emails name no order: the one Depop sale without an order id sold within NEAR of it, whatever its state;
    # WO65: of several, the one sold within CLOSE of the order (a receipt and its email: seconds apart)
    if mp == "depop" and order["sold_at"] is not None:
        loose = [r for r in rows if r["status"] != "cancelled" and r["order_id"] in (None, "")]
        if len(loose) == 1:
            return {k: v for k, v in loose[0].items() if k != "item_title"}, False
        if len(loose) > 1:
            close = [r for r in loose if _close(r, order)]
            if len(close) == 1:
                return {k: v for k, v in close[0].items() if k != "item_title"}, False
            return None, _doubts(close or loose)
    return None, False


def _close(sale: dict, order: dict, within: timedelta = CLOSE) -> bool:
    a, b = parse_time(sale["sold_at"]), order["sold_at"]
    return a is not None and b is not None and abs(a - b) <= within


def _doubts(rows: list[dict]) -> list[dict]:
    """The sales an order could be (truthy: the order is left untied), for the one private line."""
    return [{k: r.get(k) for k in ("id", "title_seen", "item_title", "sold_at")} for r in rows] or [{"id": "?"}]


def say_doubt(db: Database, mp: str, order: dict, rows: list[dict], out: core.Outbox) -> None:
    """WO65: ONE private line per order that could be several sales — naming them; it stays untied (never a guess)."""
    key = f"{DOUBT}{mp}:{order['order_id']}"
    if core.setting(db, key):
        return
    core.put_setting(db, key, iso(order["sold_at"]) if order["sold_at"] else "1")
    names = "; ".join(f"“{r.get('item_title') or r.get('title_seen') or r.get('id')}” ({r.get('id')}, sold "
                      f"{core.local_text(parse_time(r.get('sold_at'))) if parse_time(r.get('sold_at')) else '?'})"
                      for r in rows[:4])
    words = order["title"] or "no title"
    out.ops(f"🔎 {util.site_name(mp)} order {order['order_id']} ({words}, {order['status_text'] or order['status']}) "
            f"could be any of these sales: {names} — left untied, never a guess. Her “shipped <words>” settles one.")


def fold_twin(db: Database, mp: str, order: dict, sale: dict) -> str | None:
    """WO65: the same sale recorded twice — its twin (same site, same title, no order id, not merged or cancelled, sold
    within CLOSE of the order) folded into `sale`, the order's: kept as 'merged' (never deleted), its price and earlier
    sale time carried over. Returns the twin's id, or None."""
    if order["sold_at"] is None:
        return None
    title = sale.get("title_seen") or order["title"]
    rows = db.query("SELECT * FROM sales WHERE marketplace = ? AND id <> ? AND status NOT IN ('merged', 'cancelled') "
                    "AND (order_id IS NULL OR order_id = '')", (mp, sale["id"]))
    twins = [r for r in rows if _close(r, order) and title and r["title_seen"]
             and match.best(title, [(r["id"], r["title_seen"])])[0]
             and (r["item_id"] in (None, "") or r["item_id"] == sale.get("item_id"))]
    if len(twins) != 1:
        return None
    twin = twins[0]
    updates = {}
    if sale.get("price") in (None, "") and twin["price"] not in (None, ""):
        updates["price"] = twin["price"]
    if (t1 := parse_time(twin["sold_at"])) and (t0 := parse_time(sale.get("sold_at"))) and t1 < t0:
        updates["sold_at"] = twin["sold_at"]
    if updates:
        sets = ", ".join(f"{column} = ?" for column in updates)          # the columns above, nothing from outside
        db.execute(f"UPDATE sales SET {sets} WHERE id = ?", (*updates.values(), sale["id"]))
    db.execute("UPDATE sales SET status = 'merged' WHERE id = ?", (twin["id"],))
    return twin["id"]


def _near(sale: dict, order: dict) -> bool:
    """Sold within NEAR of each other (either date unknown: can't tell, so yes)."""
    a, b = parse_time(sale["sold_at"]), order["sold_at"]
    return a is None or b is None or abs(a - b) <= NEAR


def _free(sale: dict, order: dict) -> bool:
    """The sale holds no other order id."""
    return sale["order_id"] in (None, "") or sale["order_id"] == order["order_id"]


def qualifies(db: Database, order: dict, now: datetime) -> bool:
    """An order our records lack is recorded when it is recent and not cancelled, and — if it was sold before going
    live — still on its way to the buyer (finished history is left alone)."""
    sold = order["sold_at"]
    if order["status"] == "cancelled" or sold is None or now - sold > RECENT:
        return False
    live_since = parse_time(core.setting(db, "go_live_at"))
    return (live_since is not None and sold >= live_since) or order["status"] in ("to_ship", WAITING, "shipped")


def record_sale(db: Database, mp: str, order: dict, now: datetime, mode: str, out: core.Outbox) -> dict:
    """The missed SALE, once by its order id, through the same path as a sale email (take-downs, the 💰 line)."""
    message_id = f"{PREFIX}{mp}:{order['order_id']}"
    facts = {"title": order["title"], "listing_url": order["listing_url"], "listing_id": order["listing_id"],
             "sku": order["sku"], "price": order["price"], "order_id": order["order_id"],
             "sold_at": iso(order["sold_at"])}
    event = {"message_id": message_id, "thread_id": None, "marketplace": mp, "kind": "SALE",
             "subject": "found on the site by the order sweep", "received_at": iso(order["sold_at"]),
             "parsed_json": json.dumps(facts), "raw_text": None}
    if core._insert_event(db, event, "new", now):
        received = order["sold_at"]
        parsed = {**facts, "sold_at": received, "ship_by_stated": order.get("ship_by")}
        result = core._sale(db, mp, parsed, message_id, event["subject"], core._handling(db, mode, received, now), now,
                            out)
        db.execute("UPDATE email_events SET status = ?, attempts = 1 WHERE message_id = ?", (result["status"], message_id))
    return db.one("SELECT * FROM sales WHERE marketplace = ? AND order_id = ? AND status <> 'merged' "
                  "ORDER BY created_at LIMIT 1", (mp, order["order_id"]))


def transition(db: Database, mp: str, order: dict, sale: dict, seen_at: datetime, now: datetime, mode: str,
               out: core.Outbox) -> str | None:
    """The sale moved to what the site shows, through the emails' events (once each, by the order id); the words of
    what changed, or None."""
    status = order["status"]
    kinds = {"shipped": ["SHIPPED"], "delivered": ["SHIPPED", "DELIVERED"], "completed": ["SHIPPED", "COMPLETED"],
             "cancelled": ["CANCELLED"]}.get(status, [])
    done = []
    if status == "returned":
        # the owner, 2026-11-11: a return after it shipped is on its way back to her — ONE private line, relisted only
        # on her "back <words>"; a refund before it shipped is a cancellation (the Mac reads it so)
        current = db.one("SELECT * FROM sales WHERE id = ?", (sale["id"],))
        if current and core.note_return(db, current, out):
            done.append("return noted")
    for kind in kinds:
        message_id = f"{PREFIX}{mp}:{order['order_id']}:{kind}"
        at = {"SHIPPED": order["shipped_at"], "DELIVERED": order["delivered_at"],
              "COMPLETED": order["completed_at"] or order["delivered_at"]}.get(kind) or seen_at
        event = {"message_id": message_id, "thread_id": None, "marketplace": mp, "kind": kind,
                 "subject": f"seen on the site: {order['status_text'] or status}", "received_at": iso(at),
                 "parsed_json": json.dumps({"order_id": order["order_id"], "quiet": kind != "CANCELLED"}),
                 "raw_text": None}
        if not core._insert_event(db, event, "matched", now):
            continue                                       # this status was recorded before: never twice
        current = db.one("SELECT * FROM sales WHERE id = ?", (sale["id"],))
        if core.apply_followup(db, current, kind, at, core._handling(db, mode, at, now), out,
                               quiet=kind != "CANCELLED"):
            done.append(kind.lower())
    return ", ".join(done) or None


def keep(db: Database, mp: str, order: dict, sale: dict | None, seen_at: datetime) -> None:
    """The order's row: its sale and item, the site's status and words, and the first time each status was seen.
    WO66: an "awaiting_scan" order's label time — the site's own when it gives one, else the first sweep that saw it
    waiting (kept). WO72: a read older than the row's last one (a read's own `read_at`) never replaces its status."""
    row = db.one("SELECT seen_json, first_seen, status, status_text, last_seen FROM orders WHERE marketplace = ? AND "
                 "order_id = ?", (mp, order["order_id"]))
    seen = (core._loads(row["seen_json"]) if row else None) or {}
    seen.setdefault(order["status"], iso(seen_at))
    older = row is not None and (row["last_seen"] or "") > iso(seen_at)
    status, words, last = (row["status"], row["status_text"], row["last_seen"]) if older else (
        order["status"], order["status_text"], iso(seen_at))
    values = (sale["id"] if sale else None, sale["item_id"] if sale else None, order["title"], order["price"],
              iso(order["sold_at"]) if order["sold_at"] else None, status, words, json.dumps(seen, sort_keys=True),
              last)
    label = iso(order["label_at"]) if order.get("label_at") else None
    fallback = iso(seen_at) if order["status"] == WAITING else None
    if row:
        db.execute("UPDATE orders SET sale_id = COALESCE(?, sale_id), item_id = COALESCE(?, item_id), "
                   "title = COALESCE(?, title), price = COALESCE(?, price), sold_at = COALESCE(?, sold_at), "
                   "status = ?, status_text = ?, seen_json = ?, last_seen = ?, label_at = COALESCE(?, label_at, ?) "
                   "WHERE marketplace = ? AND order_id = ?",
                   (*values, label, fallback, mp, order["order_id"]))
    else:
        db.execute("INSERT INTO orders (marketplace, order_id, sale_id, item_id, title, price, sold_at, status, "
                   "status_text, seen_json, last_seen, first_seen, label_at) "
                   "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                   (mp, order["order_id"], *values, iso(seen_at), label or fallback))


def swept(db: Database) -> dict[str, str]:
    """Each site's last sweep: {site: its time}."""
    return {row["source"].split(":", 1)[1]: row["last_seen"]
            for row in db.query("SELECT source, last_seen FROM heartbeats WHERE source LIKE 'orders:%'")}
