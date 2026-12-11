"""The sales tracking's behaviour (WO33): marketplace emails in; sales, ship-by dates and take-down tasks out; the Mac's
answers; the dashboard's snapshot. Every function takes the database and `now` (aware UTC; default the current time);
the ones that act take `mode` too (default SALES_MODE):

- off     emails are stored and classified, nothing more: no sale, no message, no task;
- replay  sales are recorded and every message goes to the ops chat as "[replay] …" (telegram.py); never a task;
- live    from `go_live_at` (a setting, written by the first live call when missing) the group hears of each sale and
          the Mac gets the take-down tasks; an email dated before it is history: recorded, never announced, never
          taken down.

A sale's take-downs: one `delist_tasks` row for every OTHER marketplace where the item's listing is posted. The Mac
leases them (`take_tasks`, 10 minutes), takes the listing down and reports (`task_result`). Nothing here ever relists.
WO57: eBay's are never the Mac's — thrift-api ends the eBay listing itself, right after the transaction that made the
task (`_ebay_kick` → ebay.run_takedowns), and answers through the same `task_result`.

WO71 (the owner, 2026-11-27: unsold after 30 days → deleted on every site and posted again as a new listing): the Mac's
listing row passes posted (listing A) → queued (no address, "relisting: …") → posted (listing B). `/sync` keeps the
address a row held before (`listings.former`, `_keep_former`), so a late sale of the OLD listing is still the item's
(match.py) — and when the item is already up again on the site it sold on, that new listing gets its take-down too
(`_posted_again`: the one case of a take-down on the sale's own site). A sale whose item is back with her and
relisted (`NOT_RELISTED`) holds nothing as sold any more.

Messages are collected while a transaction runs and sent only after it commits (`Outbox`): a change that rolled back is
never announced, and a message recorded as sent is never sent twice."""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta

from . import deadlines, emails, match, quiet, telegram, util
from .db import Database
from .util import BadRequest, Conflict, NotFound, iso, parse_time, site_name

log = logging.getLogger(__name__)

LEASE = timedelta(minutes=10)
MAX_ATTEMPTS = 3
MAX_TEXT = 200_000                       # characters of an email's text kept
ACTING = ("live", "replay")              # the handlings that send messages; only "live" makes tasks
OPEN_TASKS = ("pending", "running")
RESULTS = ("done", "not_found", "failed", "sold")
MAC_PREFIX = "mac:"
SALE_COLUMNS = ("id", "marketplace", "item_id", "listing_id", "title_seen", "price", "order_id", "sold_at", "ship_by",
                "ship_by_source", "shipped_at", "delivered_at", "status", "message_id", "created_at",
                "payment", "committed_at", "cancel_from", "paid_at",       # WO68: an eBay order not paid (yet)
                "status_seen", "status_read_at", "status_via")            # WO72: the last status its site gave
# WO72: what takes a sale off the 9 PM list — a read of its site showing it on its way, done, cancelled or returned
OFF_LIST_SQL = "('shipped', 'delivered', 'completed', 'cancelled', 'returned')"
SALE_LISTS = {"open": "s.shipped_at IS NULL AND s.status NOT IN ('cancelled', 'done', 'merged')",
              "unmatched": "s.status = 'unmatched'",
              "all": "s.status <> 'merged'",
              # WO72: the sales the Mac keeps an eye on — every one the 9 PM list holds (its packages, the 📮 and ⏳
              # blocks): not shipped, not closed, no read of its site showing it gone
              "unsettled": "s.shipped_at IS NULL AND s.status NOT IN ('cancelled', 'double_sale', 'done', 'merged') "
                           f"AND COALESCE(s.status_seen, '') NOT IN {OFF_LIST_SQL} AND NOT EXISTS (SELECT 1 FROM orders "
                           f"o WHERE o.sale_id = s.id AND o.status IN {OFF_LIST_SQL})"}
# the sales a follow-up email can be about, when it doesn't name its order
FOLLOWUP_OPEN = {"SHIPPED": "s.shipped_at IS NULL AND s.status NOT IN ('cancelled', 'done', 'merged')",
                 "DELIVERED": "s.status NOT IN ('cancelled', 'done', 'merged')",
                 "COMPLETED": "s.status NOT IN ('cancelled', 'done', 'merged')",
                 "CANCELLED": "s.status NOT IN ('cancelled', 'done', 'merged')"}
# Vinted mails one sale twice — "You sold an item" (no transaction id), its shipping label minutes later (the id)
SAME_SALE_WINDOW = timedelta(days=3)
# tasks made together come out in the sites' order: Poshmark, Depop, Vinted, eBay (WO57)
SITE_SORT = ("CASE {0}marketplace WHEN 'poshmark' THEN 0 WHEN 'depop' THEN 1 WHEN 'vinted' THEN 2 WHEN 'ebay' THEN 3 "
             "ELSE 4 END")
TASK_ORDER = f"created_at, {SITE_SORT.format('')}, id"
ITEM_COLUMNS = ("title", "brand", "size", "price", "created_at",
                "all_live_at", "drop_stage", "next_drop_at", "no_drop",              # WO41: the price-drop clock
                "status", "priced", "test", "photos", "priced_at")                    # WO45 §7, WO52 §5: the safety nets
LISTING_COLUMNS = ("status", "url", "listing_id", "sku", "price", "posted_at", "price_live", "price_read_at",
                   "error", "photos_sent", "photos_live", "photos_read_at")          # WO45 §6/§7
PRICE_COLUMNS = ("item_id", "marketplace", "stage", "old_price", "new_price", "pct", "status", "attempts", "error",
                 "due_at", "done_at", "created_at")                                   # WO41: the Mac's price drops
SHARE_COLUMNS = ("source", "expected", "received", "received_at", "complete_at", "grouped_at", "carded_at", "outcome",
                 "outcome_at", "reason", "batch_id", "test",                          # WO45 §3: the share ledger
                 "items", "cards", "state", "waiting", "moved_at")                    # WO51 §6: what it waits for
NUMBERS = ("price", "price_live", "old_price", "new_price", "pct")
INTEGERS = ("drop_stage", "attempts", "priced", "test", "photos", "photos_sent", "photos_live", "expected", "received",
            "items", "cards")
TIMES = ("created_at", "posted_at", "all_live_at", "next_drop_at", "no_drop", "price_read_at", "due_at", "done_at",
         "photos_read_at", "received_at", "complete_at", "grouped_at", "carded_at", "outcome_at", "moved_at", "priced_at")


class Outbox:
    """The messages of one transaction; `flush()` sends them once it has committed."""

    def __init__(self, now: datetime, mode: str):
        self.now, self.mode, self.messages = now, mode, []

    def group(self, text: str) -> None:
        self.messages.append(("group", text))

    def ops(self, text: str) -> None:
        self.messages.append(("ops", text))

    def flush(self) -> int:
        messages, self.messages = self.messages, []
        return sum(telegram.send(text, chat, now=self.now, mode=self.mode) for chat, text in messages)


# --- settings ------------------------------------------------------------------------------------------------------

def setting(db: Database, key: str) -> str | None:
    row = db.one("SELECT value FROM settings WHERE key = ?", (key,))
    return row["value"] if row else None


def put_setting(db: Database, key: str, value: str) -> None:
    db.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
               (key, value))


def drop_setting(db: Database, key: str) -> None:
    db.execute("DELETE FROM settings WHERE key = ?", (key,))


def go_live(db: Database, now: datetime) -> datetime:
    """`go_live_at`, written as `now` by the first live call that finds it missing."""
    db.execute("INSERT INTO settings (key, value) VALUES ('go_live_at', ?) ON CONFLICT (key) DO NOTHING", (iso(now),))
    return parse_time(setting(db, "go_live_at")) or now


# --- emails --------------------------------------------------------------------------------------------------------

def process_email(db: Database, payload: dict, now: datetime | None = None, mode: str | None = None) -> dict:
    """One email from the Gmail reader, {message_id, thread_id, from, subject, date, text}: stored once (a second POST
    of the same message_id is {"status": "duplicate"} and changes nothing), classified, and — unless the mode is off —
    parsed and acted on. OTHER is "ignored" and its text is not kept; an email that can't be parsed is "failed" with
    its text kept, and the 15-minute timer tries it again (3 attempts in all)."""
    now, mode = _clock(now), mode or util.mode()
    if not isinstance(payload, dict):
        raise BadRequest("the body must be a JSON object")
    message_id = _text(payload.get("message_id")).strip()
    if not message_id or len(message_id) > 256:
        raise BadRequest("message_id is required (at most 256 characters)")
    subject = _text(payload.get("subject"))[:1000]
    text = _text(payload.get("text"))[:MAX_TEXT]
    marketplace = emails.marketplace_of(payload.get("from"))
    kind = emails.classify(marketplace, subject, text) if marketplace else "OTHER"
    event = {"message_id": message_id, "thread_id": _text(payload.get("thread_id"))[:256] or None,
             "marketplace": marketplace, "kind": kind, "subject": subject,
             "received_at": iso(parse_time(payload.get("date")) or now), "parsed_json": None,
             "raw_text": None if kind == "OTHER" else text}
    base = {"message_id": message_id, "kind": kind, "marketplace": marketplace}
    if db.one("SELECT message_id FROM email_events WHERE message_id = ?", (message_id,)):
        return {**base, "status": "duplicate"}
    # the reader's last word on an email it couldn't read (`tries`: after its 3rd try) is always told; a headers-only
    # email without it only when it might be a sale
    if payload.get("unreadable") and marketplace and mode != "off" and (payload.get("tries") or _maybe_sale(kind, subject)):
        # WO33: Gmail wouldn't give this email's text (the reader sent its headers): never a silent loss of a sale
        out = Outbox(now, mode)
        out.ops(f"📭 A {site_name(marketplace)} email arrived without its text (Gmail wouldn't give it): "
                f"\"{subject or '(no subject)'}\", {event['received_at'][:16].replace('T', ' ')} UTC — if it's a "
                "sale, check it in Gmail.")
        out.flush()
    if kind == "OTHER" or mode == "off":
        status = "ignored" if kind == "OTHER" else "new"
        if not _insert_event(db, event, status, now):
            return {**base, "status": "duplicate"}
        if mode != "off" and emails.maybe_sale(marketplace, kind, subject):
            # WO49 (live: Poshmark dropped the quotes from "just sold to", three sales filed as OTHER for three days):
            # an email that still says "sold" is never silent — one private line per email
            out = Outbox(now, mode)
            out.ops(MAYBE_SALE_LINE.format(site=site_name(marketplace), subject=subject or "(no subject)",
                                           when=local_text(parse_time(event["received_at"]) or now)))
            out.flush()
        return {**base, "status": status, **({"handling": "off"} if status == "new" else {})}
    return _process(db, event, now, mode, fresh=True)


MAYBE_SALE_LINE = ("❓ A {site} email may be a sale I didn't recognise: \"{subject}\" ({when}) — it is read again "
                   "every 15 minutes by the newest rules; nothing was taken down for it yet.")
RECLASSIFY_DAYS = 7                    # WO49: ignored emails this recent are read again by today's rules


def reclassify(db: Database, now: datetime | None = None, mode: str | None = None,
               days: int = RECLASSIFY_DAYS) -> list[dict]:
    """WO49: the emails filed as OTHER in the last `days` that today's rules call something else (a rule fixed after
    they came: live, Poshmark's "just sold to" without quotes) — processed now, by their subject (an OTHER email's text
    is never kept), as LATE: take-downs as for any sale, the message to the private chat instead of a days-late 💰
    line in the group. Every 15 minutes; idempotent (a processed email is no longer OTHER). [results]"""
    now, mode = _clock(now), mode or util.mode()
    if mode == "off":
        return []
    since = iso(now - timedelta(days=days))
    rows = db.query("SELECT * FROM email_events WHERE kind = 'OTHER' AND status = 'ignored' AND received_at >= ? "
                    "AND message_id NOT LIKE ? ORDER BY received_at", (since, f"{MAC_PREFIX}%"))
    out = []
    for event in rows:
        kind = emails.classify(event["marketplace"], event["subject"] or "", "")
        if kind == "OTHER":
            continue
        db.execute("UPDATE email_events SET kind = ? WHERE message_id = ? AND kind = 'OTHER'", (kind, event["message_id"]))
        out.append(_process(db, {**event, "kind": kind, "raw_text": ""}, now, mode, fresh=False, late=True))
    return out


SALE_WORDS = re.compile(r"\b(sold|sale|order|purchase|bought|ship|paid|payment)\b", re.I)


def _maybe_sale(kind: str, subject: str) -> bool:
    """An unreadable email worth a word to the owner: any kind but OTHER, or OTHER whose subject sounds like a sale."""
    return kind != "OTHER" or bool(SALE_WORDS.search(subject or ""))


def retry_email(db: Database, message_id: str, now: datetime | None = None, mode: str | None = None) -> dict:
    """A failed email processed again (the timer's retry); any other email is left as it is."""
    now, mode = _clock(now), mode or util.mode()
    event = db.one("SELECT * FROM email_events WHERE message_id = ?", (message_id,))
    if event is None:
        raise NotFound("no such email")
    if event["status"] != "failed" or mode == "off":
        return {"message_id": message_id, "status": event["status"], "retried": False}
    return _process(db, event, now, mode, fresh=False)


REPLAY_FROM = {"poshmark": "Poshmark <replay@poshmark.com>", "depop": "Depop <replay@depop.com>",
               "vinted": "Vinted <replay@vinted.com>"}


def replay(db: Database, now: datetime | None = None) -> dict:
    """WO33 Part I.6: the 90 days of samples through the pipeline in REPLAY mode — every message they would have sent
    goes to the ops chat as "[replay] …", no take-down is made — oldest first; an email the live poll already stored
    without its text (the reader's bytes bug) gets the sample's text and is processed again. Then ONE summary to the
    ops chat: emails, sales (matched, unmatched, sold twice), shipped, delivered, cancelled, and the reminders the
    open sales would get — counted from the database, so a second run (each email once: nothing new) says the same.
    Sales recorded twice before the Vinted rule are merged first (`merge_duplicate_sales`)."""
    now = _clock(now)
    mode = "replay"
    counts = {"emails": 0, "new": 0, "refilled": 0, "duplicates": 0}
    for row in db.query("SELECT * FROM samples WHERE COALESCE(text, '') <> '' ORDER BY received_at"):
        counts["emails"] += 1
        payload = {"message_id": row["message_id"], "from": REPLAY_FROM.get(row["marketplace"], ""),
                   "subject": row["subject"], "date": row["received_at"], "text": row["text"]}
        event = db.one("SELECT * FROM email_events WHERE message_id = ?", (row["message_id"],))
        read = emails.classify(row["marketplace"], row["subject"] or "", row["text"] or "")
        if (event is not None and read != "OTHER" and not (event["raw_text"] or "").strip()
                and event["status"] in ("failed", "new", "ignored")):
            # stored by the live poll without its text (the reader's bytes bug): the sample's text, processed again
            db.execute("UPDATE email_events SET raw_text = ?, kind = ?, status = 'failed' WHERE message_id = ?",
                       (row["text"], read, row["message_id"]))
            counts["refilled"] += 1
            retry_email(db, row["message_id"], now, mode)
        elif event is not None:
            counts["duplicates"] += 1
            continue
        else:
            counts["new"] += 1
            process_email(db, payload, now, mode)
    counts["merged"] = len(merge_duplicate_sales(db))
    # the summary from the database: the same however many times the replay runs
    sales = db.query("SELECT s.item_id, s.status FROM sales s JOIN samples m ON m.message_id = s.message_id "
                     "WHERE s.status <> 'merged'")
    counts["sales"] = len(sales)
    counts["double"] = sum(1 for s in sales if s["status"] == "double_sale")
    counts["matched"] = sum(1 for s in sales if s["item_id"] and s["status"] != "double_sale")
    counts["unmatched"] = sum(1 for s in sales if not s["item_id"])
    kinds = {row["kind"]: int(row["n"]) for row in db.query(
        "SELECT e.kind, COUNT(*) AS n FROM email_events e JOIN samples m ON m.message_id = e.message_id GROUP BY e.kind")}
    for kind in ("SHIPPED", "DELIVERED", "CANCELLED"):
        counts[kind.lower()] = kinds.get(kind, 0)
    counts["other"] = sum(n for kind, n in kinds.items() if kind not in ("SALE", "SHIPPED", "DELIVERED", "CANCELLED"))
    open_sales = db.query("SELECT ship_by FROM sales WHERE shipped_at IS NULL AND status NOT IN ('cancelled', 'done', "
                          "'double_sale', 'merged') AND ship_by IS NOT NULL")
    today = deadlines.local(now).date()
    counts["reminders_ahead"] = sum(1 for s in open_sales if date.fromisoformat(s["ship_by"]) >= today)
    counts["overdue"] = sum(1 for s in open_sales if date.fromisoformat(s["ship_by"]) < today)
    out = Outbox(now, mode)
    out.ops(f"Replay of {counts['emails']} emails (90 days): {counts['sales']} sales — {counts['matched']} matched to our "
            f"items, {counts['unmatched']} unmatched (listed by hand before the agent), {counts['double']} sold twice; "
            f"{counts['shipped']} shipped, {counts['delivered']} delivered / completed, {counts['cancelled']} cancelled; "
            f"{counts['other']} other (offers, likes, promotions). Open sales not shipped: "
            f"{counts['reminders_ahead']} with reminders still ahead, {counts['overdue']} past their ship-by.")
    out.flush()
    return counts


def store_samples(db: Database, samples: object) -> dict:
    """The developer's examples ({"samples": [the /email payloads]}): each message once; one not from a marketplace
    address, or without a message_id, is skipped."""
    if not isinstance(samples, list):
        raise BadRequest("samples must be a list")
    counts = {"stored": 0, "duplicates": 0, "skipped": 0}
    with db.tx():
        for sample in samples:
            message_id = _text(sample.get("message_id")).strip() if isinstance(sample, dict) else ""
            marketplace = emails.marketplace_of(sample.get("from")) if message_id else None
            if not marketplace or len(message_id) > 256:
                counts["skipped"] += 1
                continue
            received = parse_time(sample.get("date"))
            text = _text(sample.get("text"))[:MAX_TEXT]
            added = db.execute("INSERT INTO samples (message_id, marketplace, subject, received_at, text) VALUES (?, ?, ?, ?, ?) "
                               "ON CONFLICT (message_id) DO NOTHING",
                               (message_id, marketplace, _text(sample.get("subject"))[:1000], iso(received) if received else None,
                                text))
            if not added and text and db.execute(   # WO33: a sample stored without its text gets it when sent again
                    "UPDATE samples SET text = ? WHERE message_id = ? AND (text IS NULL OR text = '')", (text, message_id)):
                counts["filled"] = counts.get("filled", 0) + 1
                continue
            counts["stored" if added else "duplicates"] += 1
    return counts


def _insert_event(db: Database, event: dict, status: str, now: datetime, attempts: int = 0) -> int:
    """The email_events row (1), or 0 when its message_id is already there."""
    return db.execute(
        "INSERT INTO email_events (message_id, thread_id, marketplace, kind, subject, received_at, parsed_json, raw_text, "
        "status, attempts, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (message_id) DO NOTHING",
        (event["message_id"], event.get("thread_id"), event["marketplace"], event["kind"], event["subject"],
         event["received_at"], event.get("parsed_json"), event.get("raw_text"), status, attempts, iso(now)))


def _process(db: Database, event: dict, now: datetime, mode: str, fresh: bool, late: bool = False) -> dict:
    """Parses and acts on one email in ONE transaction with its row (`fresh`: the row is inserted there too), so a crash
    leaves either the whole result or nothing, and the reader's retry starts clean. A failure is stored as `failed`
    with the text kept (the timer retries it); it is never lost. `late` (WO49, `reclassify`): an email found after the
    fact — its sale's message goes to the private chat, not the group."""
    message_id = event["message_id"]
    received = parse_time(event["received_at"]) or now
    base = {"message_id": message_id, "kind": event["kind"], "marketplace": event["marketplace"]}
    out = Outbox(now, mode)
    try:
        parsed = _facts_of(event, received)
        if late:
            parsed["late"] = True
        handling = _handling(db, mode, received, now)
        with db.tx():
            if fresh and not _insert_event(db, event, "new", now):
                return {**base, "status": "duplicate"}
            if event["kind"] == "SALE":
                result = _sale(db, event["marketplace"], parsed, message_id, event["subject"], handling, now, out)
            elif event["kind"] in emails.NOTICES:     # WO74 §8 2b: a site's last warning before it cancels
                result = _final_notice(db, event["marketplace"], parsed, event["subject"], received, handling, out)
            elif event["kind"] == "ACCOUNT":         # WO74 §8 7b: an email about the account itself
                result = _account_email(db, event["marketplace"], event["subject"], received, handling, out,
                                        late=bool(parsed.get("late")), kept=bool((event.get("raw_text") or "").strip()))
            else:
                result = _followup(db, event["kind"], event["marketplace"], parsed, event["subject"], received, handling,
                                   out)
            db.execute("UPDATE email_events SET status = ?, parsed_json = ?, attempts = COALESCE(attempts, 0) + 1 "
                       "WHERE message_id = ?", (result["status"], _dumps(parsed), message_id))
    except Exception as e:  # noqa: BLE001 — stored as failed and retried by the timer, never lost
        reason = str(e) if isinstance(e, emails.ParseError) else f"{type(e).__name__}: {e}"[:300]
        if not isinstance(e, emails.ParseError):          # the type and place only: never the email's text (WO35)
            log.error("email %s could not be processed: %s", message_id, util.where(e))
        kept = (_loads(event.get("parsed_json")) or {}) if message_id.startswith(MAC_PREFIX) else {}
        failed = _dumps({**kept, "error": reason})
        if fresh:
            if not _insert_event(db, {**event, "parsed_json": failed}, "failed", now, attempts=1):
                return {**base, "status": "duplicate"}
        else:
            db.execute("UPDATE email_events SET status = 'failed', parsed_json = ?, attempts = COALESCE(attempts, 0) + 1 "
                       "WHERE message_id = ?", (failed, message_id))
        return {**base, "status": "failed", "error": reason}
    out.flush()
    _ebay_kick(db, now, mode)                 # WO57: a take-down on eBay this sale made is done from here, at once
    return {**base, **result, "handling": handling}


def _ebay_kick(db: Database, now: datetime, mode: str) -> None:
    """WO57: after a transaction that may have made an eBay take-down has committed — thrift-api ends the eBay listing
    itself, now, whatever the Mac does (ebay.kick: never inside a transaction, never raising)."""
    from . import ebay
    ebay.kick(db, now, mode)


def _facts_of(event: dict, received: datetime) -> dict:
    """The email's parsed facts; for a sale the Mac found (message_id "mac:…") the facts it sent, stored at once."""
    if event["message_id"].startswith(MAC_PREFIX):
        facts = _loads(event["parsed_json"]) or {}
        facts.pop("error", None)
        return {**facts, "sold_at": parse_time(facts.get("sold_at")) or received, "ship_by_stated": None}
    return emails.parse(event["marketplace"], event["kind"], event["subject"] or "", event["raw_text"] or "", received)


def _handling(db: Database, mode: str, received: datetime, now: datetime) -> str:
    """"replay", or in live mode "live" — "history" for an email dated before go_live_at."""
    if mode != "live":
        return "replay"
    return "history" if received < go_live(db, now) else "live"


# --- a sale --------------------------------------------------------------------------------------------------------

# WO53 §6 (the owner): a sale the agent can't tie to one of its items is said once, quietly — never a question; the
# agent checked its records itself (the address, the SKU, the title, then its words and the price)
NOT_OURS = "Sold on {site}: {title} — not one of the agent's listings, nothing to take down."
# WO68: an eBay order not paid yet — the group's line instead of the 💰 one (unpaid.py); and when it is cancelled
UNPAID_SOLD_LINE = "🛒 Sold on eBay: {title}{price} · not paid yet, don't ship."
UNPAID_CANCELLED_LINE = "↩️ {title}: the eBay buyer didn't pay — cancelled and relisted everywhere."

def _short(title: str | None, limit: int = 70) -> str:
    """A sale's title as the quiet line says it: whole words, never cut mid-word."""
    t = " ".join(str(title or "").split())
    if len(t) <= limit:
        return t
    cut = t[:limit - 1].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "…"


def _sale(db: Database, mp: str, parsed: dict, message_id: str, subject: str | None, handling: str, now: datetime,
          out: Outbox) -> dict:
    """A SALE: one sales row (a second email about the same order or the same item's sale on this site only fills in
    what the first lacked), matched to an item; live, the take-down tasks; acting, the group's message."""
    sold_at = util.aware(parsed.get("sold_at") or now)
    item_id, how = match.match_sale(db, mp, parsed)
    same = _same_sale(db, mp, parsed.get("order_id"), item_id, parsed.get("title"), sold_at)
    if same is None and parsed.get("reminder"):
        same = _reminded_sale(db, mp, parsed.get("title"), sold_at)       # WO49: the sale this reminder is about
    if same is not None:
        _fill_sale(db, same, parsed)
        return {"status": "parsed", "sale_id": same["id"], "sale_status": same["status"], "item_id": same["item_id"],
                "duplicate": True}
    late = bool(parsed.get("late") or parsed.get("reminder"))
    if parsed.get("reminder"):
        # WO49: a sale whose first email was missed, found by Poshmark's reminder to ship it — it sold days ago: the
        # ship-by is the reminder's own date (or its day), never a week from the reminder
        stated = parsed.get("ship_by_stated")
        ship_day, source = (stated, "email") if isinstance(stated, date) else (deadlines.local(sold_at).date(), "reminder")
    else:
        ship_day, source = deadlines.ship_by(mp, sold_at, parsed.get("ship_by_stated"))
    sale_id = util.new_id("s_")
    first = _sale_elsewhere(db, item_id, mp) if item_id else None
    status = "unmatched" if item_id is None else "double_sale" if first else "matched"
    db.execute("INSERT INTO sales (id, marketplace, item_id, listing_id, title_seen, price, order_id, sold_at, ship_by, "
               "ship_by_source, shipped_at, delivered_at, status, message_id, created_at) "
               "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?)",
               (sale_id, mp, item_id, parsed.get("listing_id"), parsed.get("title"), util.number(parsed.get("price")),
                parsed.get("order_id"), iso(sold_at), ship_day.isoformat(), source, status, message_id, iso(now)))
    unpaid = parsed.get("unpaid") if isinstance(parsed.get("unpaid"), dict) else None
    if unpaid:                  # WO68: an eBay order not paid yet (unpaid.py) — "not paid yet, don't ship"
        db.execute("UPDATE sales SET payment = 'unpaid', committed_at = ?, cancel_from = ?, pay_ref = ? WHERE id = ?",
                   (unpaid.get("committed_at"), unpaid.get("cancel_from"), unpaid.get("pay_ref"), sale_id))
    tasks = []
    if status == "matched" and handling == "live":
        tasks = _create_tasks(db, sale_id, item_id, mp, now)
        if tasks:
            status = "delisting"
            db.execute("UPDATE sales SET status = 'delisting' WHERE id = ?", (sale_id,))
    if handling in ACTING:
        title, site = _title(db, item_id, parsed.get("title"), parsed.get("listing_id")), site_name(mp)
        if status == "double_sale":
            _sold_twice(db, out, item_id, title, site_name(first["marketplace"]), site, now)
        elif hers(mp, item_id):
            pass                  # WO57: an eBay sale of a listing that isn't ours is hers — the quiet line below, no more
        elif late:
            # WO49: found after the fact (a rule fixed since, or the ship reminder): the private chat hears it with
            # what was done — the group already knows from the site itself, and a days-late 💰 line would confuse
            why = "by Poshmark's reminder to ship it" if parsed.get("reminder") else "late (its email wasn't recognised)"
            down = f" Taking it down on {util.and_list([site_name(t['marketplace']) for t in tasks])}." if tasks else ""
            out.ops(f"💰 Found {why}: {_sold_line(site, title, parsed.get('price'), ship_day)[2:]}{down}")
        elif unpaid:
            amount = f" — {util.money(parsed.get('price'))}" if util.number(parsed.get("price")) is not None else ""
            out.group(UNPAID_SOLD_LINE.format(title=title, price=amount))
        else:
            out.group(_sold_line(site, title, parsed.get("price"), ship_day))
        if tasks and handling == "live":
            _by_hand(db, sale_id, item_id, title, tasks, now, out)      # WO74 §8 1c: the Mac can't, she can
        if status == "unmatched":
            out.ops(NOT_OURS.format(site=site, title=_short(parsed.get("title") or subject or title)))
    return {"status": "unmatched" if status == "unmatched" else "matched", "sale_id": sale_id, "sale_status": status,
            "item_id": item_id, "matched_by": how, "ship_by": ship_day.isoformat(), "tasks": [t["id"] for t in tasks]}


# WO74 §8 1c (the owner, 2026-12-11): a sale whose item is still listed on a site the Mac takes down (Poshmark, Depop,
# Vinted) while the Mac can't — closed, asleep, off, its lid shut, its quiet hours — is told to the group AT ONCE, with
# each listing's own edit page, Poshmark first (a double sale there can cost her account): before, the late line came
# 2 hours later (68% of the hours a listing stayed up after a sale, Oct–Dec, were the Mac closed or asleep). Said once:
# it stands for the 2-hour late line too (`LATE_SAID`). eBay is never in it: thrift-api ends it itself.
MAC_SITES = ("poshmark", "depop", "vinted")
REACH_AFTER = timedelta(minutes=20)        # the Mac beats every 15 minutes (+ 5 of slack, as timers.mac_silent)
QUIET_REACH = timedelta(minutes=6)         # its quiet-hours job beats every 2 minutes (WO74 §8 1b)
BY_HAND_WHY = {"off": "The Mac is closed or off", "lid": "The Mac's lid is closed",
               "quiet": "The Mac is in its quiet hours"}
BY_HAND_HOW = {"poshmark": "Not for Sale", "depop": "delete it", "vinted": "Hide"}


def takedown_reach(db: Database, now: datetime) -> dict:
    """What the Mac can take down NOW: {"why": None | "off" | "lid" | "quiet", "sites": frozenset, "until"}.
    - No heartbeat ever (a fresh install, the tests): nothing known — the three, as timers.mac_watch says "never".
    - The quiet hours (8:30 AM – 2:00 PM: its worker is stopped, it doesn't beat): the sites its quiet-hours job names
      in its own heartbeat (source `mac-quiet`, every 2 minutes — WO74 §8 1b: Poshmark's take-downs run in the quiet
      hours; {"takedown_sites": [...], "lid": "open" | "closed"}) while that beat is fresh (QUIET_REACH) and its lid
      open; with `allow_takedowns`, every site when the Mac was up as the quiet hours began; else nothing.
    - Its heartbeat older than REACH_AFTER: nothing (closed, asleep or off); its `lid` "closed" (when the beat says):
      nothing; else the three."""
    beat = db.one("SELECT last_seen, info FROM heartbeats WHERE source = 'mac'")
    if beat is None:
        return {"why": None, "sites": frozenset(MAC_SITES)}     # never heard from a Mac: nothing known to say
    seen = parse_time(beat["last_seen"])
    info = _loads(beat["info"]) or {}
    q = quiet.read(db)
    if quiet.is_quiet(now, q):
        began = max((a for a, b in quiet.spans(now - timedelta(days=1), now + timedelta(seconds=1), q) if a <= now),
                    default=now)
        sites: frozenset = frozenset()
        job = db.one("SELECT last_seen, info FROM heartbeats WHERE source = 'mac-quiet'")
        job_seen = parse_time(job["last_seen"]) if job else None
        if job_seen is not None and now - job_seen <= QUIET_REACH:
            got = _loads(job["info"]) or {}
            named = got.get("takedown_sites")
            if str(got.get("lid") or "").lower() != "closed" and isinstance(named, list):
                sites = frozenset(s for s in named if s in MAC_SITES)
        elif q.allow_takedowns and seen is not None and seen >= began - REACH_AFTER:
            sites = frozenset(MAC_SITES)                       # up as the quiet hours began, its take-downs allowed
        return {"why": None if sites == frozenset(MAC_SITES) else "quiet", "sites": sites, "until": q.end}
    if seen is None or now - seen > REACH_AFTER:
        return {"why": "off", "sites": frozenset()}
    if str(info.get("lid") or "").lower() == "closed":
        return {"why": "lid", "sites": frozenset()}
    return {"why": None, "sites": frozenset(MAC_SITES)}


def edit_link(marketplace: str, url: str | None, listing_id: str | None) -> str | None:
    """The listing's own edit page (verified on each site, CLAUDE.md): Poshmark /edit-listing/<24 hex>, Depop
    /products/edit/<slug>/, Vinted /items/<id>/edit; else the listing's address; None without either."""
    ident = str(listing_id or "").strip() or emails.listing_id_from_url(marketplace, url)
    if marketplace == "poshmark" and ident and re.fullmatch(r"[0-9a-f]{24}", ident.lower()):
        return f"https://poshmark.com/edit-listing/{ident.lower()}"
    if marketplace == "depop" and url and (slug := emails.listing_id_from_url("depop", url)):
        return f"https://www.depop.com/products/edit/{slug}/"
    if marketplace == "vinted" and ident and ident.isdigit():
        return f"https://www.vinted.com/items/{ident}/edit"
    return url or None


def _by_hand(db: Database, sale_id: str, item_id: str, title: str, tasks: list[dict], now: datetime,
             out: Outbox) -> bool:
    """WO74 §8 1c: the group's line when the Mac can't take the item down now; True when said."""
    reach = takedown_reach(db, now)
    left = [t for t in tasks if t["marketplace"] in MAC_SITES and t["marketplace"] not in reach["sites"]]
    if not left or setting(db, LATE_SAID + sale_id):
        return False
    why = BY_HAND_WHY[reach["why"] or "off"]
    if reach["why"] == "quiet":
        why += f" until {quiet._hm(reach['until'])}"
    lines = [f"⚠️ {why} — take {title} down by hand now:"]
    for task in sorted(left, key=lambda t: util.SITE_ORDER.get(t["marketplace"], 99)):
        row = db.one("SELECT url, listing_id FROM listings WHERE item_id = ? AND marketplace = ?",
                     (item_id, task["marketplace"])) or {}
        link = edit_link(task["marketplace"], row.get("url"), row.get("listing_id"))
        lines.append(f"{site_name(task['marketplace'])} ({BY_HAND_HOW[task['marketplace']]})"
                     + (f": {link}" if link else ""))
    put_setting(db, LATE_SAID + sale_id, iso(now))        # the 2-hour late line would say it again: never twice
    out.group("\n".join(lines))
    return True


def hers(marketplace: str | None, item_id: str | None) -> bool:
    """WO57 (the owner): a sale on eBay of a listing that isn't one of the agent's — she lists there by hand too, and
    those sales are hers: recorded, ONE quiet private line, and nothing in the group (no 💰 line, no reminder, no
    cancellation line). On the other three sites a sale that matched no item is said as before."""
    return marketplace == util.EBAY and not item_id


def _same_sale(db: Database, mp: str, order_id: str | None, item_id: str | None, title: str | None = None,
               sold_at: datetime | None = None) -> dict | None:
    """The sale a second email is about: the same order on this site, else this item's open sale on this site (one
    listing sells once) unless its order id says it's another order; else (WO33, an item that isn't ours) the sale
    whose first email had no order id, with this title, on this site, at most 3 days before — Vinted's "You sold an
    item" and its shipping label. Never two emails without an order id: two of a kind sold the same week stay two."""
    if order_id:
        row = db.one("SELECT * FROM sales WHERE marketplace = ? AND order_id = ? AND status <> 'merged' "
                     "ORDER BY created_at LIMIT 1", (mp, order_id))
        if row:
            return row
    if item_id:
        row = db.one("SELECT * FROM sales WHERE marketplace = ? AND item_id = ? AND status NOT IN ('cancelled', 'merged') "
                     "ORDER BY created_at LIMIT 1", (mp, item_id))
        if row and (not order_id or not row["order_id"] or row["order_id"] == order_id):
            return row
    elif order_id and title and sold_at:
        return _first_of_pair(db, mp, title, sold_at)
    return None


def _first_of_pair(db: Database, mp: str, title: str | None, sold_at: datetime | None) -> dict | None:
    """The sale recorded from an email without an order id (Vinted's "You sold an item"), with this title, on this
    site, at most 3 days before `sold_at`; not one of ours (ours are found by their item)."""
    if not title or not sold_at:
        return None
    rows = db.query("SELECT * FROM sales WHERE marketplace = ? AND item_id IS NULL AND order_id IS NULL "
                    "AND status NOT IN ('cancelled', 'merged') ORDER BY created_at", (mp,))
    for row in rows:
        first = parse_time(row["sold_at"])
        if same_title(row["title_seen"], title) and first and timedelta(0) <= sold_at - first <= SAME_SALE_WINDOW:
            return row
    return None


REMINDED_WITHIN = timedelta(days=14)     # WO49: a ship reminder is about a sale on its site this recent, same title


def _reminded_sale(db: Database, mp: str, title: str | None, sent_at: datetime) -> dict | None:
    """WO49: the sale a ship reminder is about — this site, the same title (case and punctuation aside), sold at most
    REMINDED_WITHIN before the reminder, not cancelled; the newest such. None: the reminder is the sale's first word."""
    if not title:
        return None
    rows = db.query("SELECT s.*, i.title AS item_title FROM sales s LEFT JOIN items i ON i.id = s.item_id "
                    "WHERE s.marketplace = ? AND s.status NOT IN ('cancelled', 'merged') ORDER BY s.sold_at DESC", (mp,))
    for row in rows:
        sold = parse_time(row["sold_at"])
        if sold is None or not (timedelta(0) <= sent_at - sold <= REMINDED_WITHIN):
            continue
        if same_title(row["title_seen"], title) or same_title(row["item_title"], title):
            return {k: v for k, v in row.items() if k != "item_title"}
    return None


def same_title(a: str | None, b: str | None) -> bool:
    """The same title, case, spacing and punctuation aside."""
    words = lambda t: re.findall(r"\w+", (t or "").casefold())  # noqa: E731
    return bool(words(a)) and words(a) == words(b)


def merge_duplicate_sales(db: Database) -> list[list[str]]:
    """WO33: the sales recorded twice before the rule above (the replay's Vinted pairs): the later row — the label's,
    with the order id — folded into the first (the order id, a stated ship-by, shipped / delivered / done / cancelled)
    and kept as 'merged' (never deleted; every list leaves it out). Items of ours are never in a pair: their second
    email always found the first. [[kept, merged], …]; a second run finds none."""
    pairs = []
    with db.tx():
        later = db.query("SELECT * FROM sales WHERE item_id IS NULL AND order_id IS NOT NULL "
                         "AND status NOT IN ('merged') ORDER BY created_at")
        for s2 in later:
            first = _first_of_pair(db, s2["marketplace"], s2["title_seen"], parse_time(s2["sold_at"]))
            if first is None or first["id"] == s2["id"]:
                continue
            updates = {"order_id": s2["order_id"]}
            if s2["ship_by_source"] == "email" and first["ship_by_source"] != "email":
                updates.update(ship_by=s2["ship_by"], ship_by_source="email")
            for column in ("listing_id", "price", "shipped_at", "delivered_at"):
                if first[column] in (None, "") and s2[column] not in (None, ""):
                    updates[column] = s2[column]
            if s2["status"] in ("done", "cancelled") and first["status"] not in ("done", "cancelled"):
                updates["status"] = s2["status"]
            sets = ", ".join(f"{column} = ?" for column in updates)
            db.execute(f"UPDATE sales SET {sets} WHERE id = ?", (*updates.values(), first["id"]))
            db.execute("UPDATE sales SET status = 'merged' WHERE id = ?", (s2["id"],))
            pairs.append([first["id"], s2["id"]])
    return pairs


def _fill_sale(db: Database, sale: dict, parsed: dict) -> None:
    """What a second email about the same sale adds: the fields the first lacked, a ship-by date it states."""
    updates = {}
    for column, key in (("order_id", "order_id"), ("listing_id", "listing_id"), ("title_seen", "title"), ("price", "price")):
        if sale[column] in (None, "") and parsed.get(key) not in (None, ""):
            updates[column] = util.number(parsed[key]) if column == "price" else parsed[key]
    stated = parsed.get("ship_by_stated")
    if isinstance(stated, date) and sale["ship_by_source"] != "email":
        updates.update(ship_by=stated.isoformat(), ship_by_source="email")
    if updates:
        sets = ", ".join(f"{column} = ?" for column in updates)          # the columns above, nothing from outside
        db.execute(f"UPDATE sales SET {sets} WHERE id = ?", (*updates.values(), sale["id"]))


def _sale_elsewhere(db: Database, item_id: str, mp: str, exclude: str | None = None) -> dict | None:
    """The item's first sale that stands (not cancelled) on another marketplace."""
    return db.one("SELECT * FROM sales WHERE item_id = ? AND marketplace <> ? AND status NOT IN ('cancelled', 'merged') "
                  "AND id <> ? "
                  "ORDER BY sold_at, created_at LIMIT 1", (item_id, mp, exclude or ""))


def _create_tasks(db: Database, sale_id: str | None, item_id: str, mp: str, now: datetime,
                  skip: tuple[str, ...] = OPEN_TASKS) -> list[dict]:
    """A pending take-down for every other marketplace where the item is posted: one per sale and site, and none for a
    site where the item already has a task in a `skip` status (one under way, by default). WO71: and for the site it
    sold ON when the listing that sold is one the row held before and the item is posted there again (`_posted_again`)."""
    rows = db.query("SELECT marketplace, url FROM listings WHERE item_id = ? AND marketplace <> ? AND status = 'posted'",
                    (item_id, mp))
    if again := _posted_again(db, sale_id, item_id, mp):
        rows.append(again)
    marks = ", ".join("?" * len(skip))
    tasks = []
    for row in sorted(rows, key=lambda r: util.SITE_ORDER.get(r["marketplace"], 99)):
        if db.one(f"SELECT id FROM delist_tasks WHERE marketplace = ? AND ((sale_id IS NOT NULL AND sale_id = ?) "
                  f"OR (item_id = ? AND status IN ({marks}))) LIMIT 1", (row["marketplace"], sale_id, item_id, *skip)):
            continue
        if sale_id:                                # WO41: how many price drops the item had when it sold (once)
            db.execute("UPDATE sales SET drops = (SELECT drop_stage FROM items WHERE id = ?) WHERE id = ? "
                       "AND drops IS NULL", (item_id, sale_id))
        task_id = util.new_id("t_")
        db.execute("INSERT INTO delist_tasks (id, sale_id, item_id, marketplace, listing_url, status, attempts, created_at) "
                   "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)", (task_id, sale_id, item_id, row["marketplace"], row["url"],
                                                                iso(now)))
        tasks.append({"id": task_id, "marketplace": row["marketplace"]})
    return tasks


POSTED_AGAIN_WITHIN = timedelta(days=1)    # WO71: a listing replaced this close to its sale sold just before its relist


def _posted_again(db: Database, sale_id: str | None, item_id: str, mp: str) -> dict | None:
    """WO71: the sale names the listing its site's row held BEFORE — the old one sold seconds before the Mac deleted it
    for its relist, its email or order came after — and the item is posted on that site again as another listing: that
    new listing must come down too (its row {marketplace, url}), like the ones on the other sites. None for the usual
    sale (the row's own listing sold), a row not posted, a listing id the row never held, or an old listing replaced
    more than a day from the sale (an old sale and a listing put up again since, by her or after a return): never a
    guess."""
    sale = db.one("SELECT listing_id, sold_at FROM sales WHERE id = ?", (sale_id,)) if sale_id else None
    sold = str(sale["listing_id"] or "").strip().lower() if sale else ""
    if not sold:
        return None
    row = db.one("SELECT marketplace, url, listing_id, former FROM listings WHERE item_id = ? AND marketplace = ? "
                 "AND status = 'posted'", (item_id, mp))
    if row is None or sold in match.listing_ids(mp, row["listing_id"], row["url"]):
        return None
    old = next((entry for entry in match.former(row["former"])
                if sold in match.listing_ids(mp, entry.get("listing_id"), entry.get("url"))), None)
    left, sold_at = parse_time((old or {}).get("until")), parse_time(sale["sold_at"])
    if left is None or sold_at is None or abs(left - sold_at) > POSTED_AGAIN_WITHIN:
        return None
    return {"marketplace": row["marketplace"], "url": row["url"]}


# WO40 — the UGG (sold on Depop 2026-10-16, still live on Poshmark and Vinted the next morning, nobody told): every
# site where a sold item is still posted gets its take-down whenever we learn of it, and the API itself says when one
# is late — without the Mac.
STANDING = ("matched", "delisting", "done")      # a sale that stands: matched to an item, not cancelled / double / merged
# WO71 — … and not one whose item is back with her and was put up again (a return, her "back <words>": GET /tasks
# "relist", `relist` wanted / done): that sale holds nothing as sold and takes nothing down any more — the listings
# posted again are the relist itself. A cancelled sale is out by its status already. (SQL on `sales s`.)
NOT_RELISTED = "COALESCE(s.relist, '') NOT IN ('wanted', 'done')"
LATE_AFTER = timedelta(hours=2)
FOUND_LATE = timedelta(hours=1)            # WO49: a sale recorded this long after it sold was found late
LATE_SAID = "takedown_late:"                     # settings: + sale id, the late line said (once)
REOPENED = "takedown_reopened:"                  # settings: + task id, a failed take-down handed out once more
TAKEN_DOWN = ("done", "not_found", "sold")


def _live_since(db: Database) -> str | None:
    """go_live_at as stored — read only (go_live() would start the clock; a dashboard read never may)."""
    when = parse_time(setting(db, "go_live_at"))
    return iso(when) if when else None


def _standing_sale(db: Database, item_id: str, now: datetime) -> dict | None:
    """The item's first sale that stands and was handled live (sold since going live). WO71: not one whose item is back
    with her and relisted (`NOT_RELISTED`) — its listings are up again on purpose, the new ones too."""
    since = _live_since(db)
    if since is None:
        return None
    marks = ", ".join("?" * len(STANDING))
    return db.one(f"SELECT s.* FROM sales s WHERE s.item_id = ? AND s.status IN ({marks}) AND s.sold_at >= ? "
                  f"AND {NOT_RELISTED} ORDER BY s.sold_at, s.created_at LIMIT 1", (item_id, *STANDING, since))


def ensure_takedowns(db: Database, item_id: str, now: datetime, mode: str, reopen: bool = False) -> list[dict]:
    """WO40: the item sold (a standing live sale): every other site where our mirror shows it posted gets its
    take-down — a listing the sync brought after the sale, a task never made. `reopen` (the order sweep): a take-down
    left to the owner whose listing is still posted is handed to the Mac once more (once per task). Live mode only."""
    if mode != "live" or not item_id:
        return []
    sale = _standing_sale(db, item_id, now)
    if sale is None:
        return []
    tasks = _create_tasks(db, sale["id"], item_id, sale["marketplace"], now)
    if reopen:
        for task in db.query("SELECT t.id, t.marketplace FROM delist_tasks t JOIN listings l ON l.item_id = t.item_id "
                             "AND l.marketplace = t.marketplace WHERE t.sale_id = ? AND t.status = 'failed' "
                             "AND l.status = 'posted'", (sale["id"],)):
            if setting(db, REOPENED + task["id"]):
                continue
            put_setting(db, REOPENED + task["id"], iso(now))
            db.execute("UPDATE delist_tasks SET status = 'pending', attempts = 0, lease_until = NULL, done_at = NULL "
                       "WHERE id = ?", (task["id"],))
            tasks.append({"id": task["id"], "marketplace": task["marketplace"], "reopened": True})
    if tasks and sale["status"] == "matched":
        db.execute("UPDATE sales SET status = 'delisting' WHERE id = ?", (sale["id"],))
    return tasks


def _takedown_age(since: datetime, now: datetime, q: quiet.Quiet, need: timedelta = LATE_AFTER) -> bool:
    """`need` of the Mac's time to take it down since `since`: WO54 §3 — its take-downs wait in the quiet hours (unless
    the owner set `allow_takedowns`), so those hours don't count."""
    return now - since >= need if q.allow_takedowns else quiet.aged(since, now, need, q)


def late_takedowns(db: Database, now: datetime, q: quiet.Quiet | None = None) -> list[dict]:
    """The live sales 2 hours old or more whose item is still up somewhere: a take-down not done (pending, running,
    failed), or a site our mirror shows posted with none. [{sale_id, item_id, title, sold_on, sites}] — the dashboard's
    flag, and the 15-minute timer's one group line. WO54 §3: the 2 hours are the Mac's working time (its take-downs
    wait in the quiet hours unless `allow_takedowns`): a sale at 10 AM is late at 4 PM, not at noon."""
    marks = ", ".join("?" * len(STANDING))
    done_marks = ", ".join("?" * len(TAKEN_DOWN))
    late = []
    since = _live_since(db)
    if since is None:
        return late
    q = q or quiet.read(db)
    for sale in db.query(f"SELECT * FROM sales WHERE item_id IS NOT NULL AND status IN ({marks}) AND sold_at >= ? "
                         "AND sold_at <= ? ORDER BY sold_at, id", (*STANDING, since, iso(now - LATE_AFTER))):
        # WO49: the 2 hours run from when the sale was KNOWN — a sale found late (its email read again by a fixed
        # rule, the ship reminder, the Mac seeing it sold) gets its take-downs' chance before the group is asked
        known, sold = parse_time(sale["created_at"]), parse_time(sale["sold_at"])
        if known is not None and sold is not None and known - sold >= FOUND_LATE and not _takedown_age(known, now, q):
            continue
        if sold is not None and not _takedown_age(sold, now, q):
            continue                                    # WO54 §3: not 2 h of the Mac's time yet
        first = _standing_sale(db, sale["item_id"], now)
        if first is None or first["id"] != sale["id"]:
            continue                                    # a later sale of the same item: the first one speaks
        open_tasks = {t["marketplace"] for t in db.query(
            f"SELECT marketplace FROM delist_tasks WHERE sale_id = ? AND status NOT IN ({done_marks})",
            (sale["id"], *TAKEN_DOWN))}
        down = {t["marketplace"] for t in db.query(
            f"SELECT marketplace FROM delist_tasks WHERE item_id = ? AND status IN ({done_marks})",
            (sale["item_id"], *TAKEN_DOWN))}
        posted = {r["marketplace"] for r in db.query(
            "SELECT marketplace FROM listings WHERE item_id = ? AND marketplace <> ? AND status = 'posted'",
            (sale["item_id"], sale["marketplace"]))}
        # the site it sold ON is never in `posted`; it is here only with a take-down of its own still open (WO71: the
        # item posted there again as a new listing after the one that sold — `_posted_again`)
        sites = (open_tasks | posted) - down
        if sites:
            late.append({"sale_id": sale["id"], "item_id": sale["item_id"],
                         "title": _title(db, sale["item_id"], sale["title_seen"], sale["listing_id"]),
                         "sold_on": sale["marketplace"],
                         "sites": sorted(sites, key=lambda m: util.SITE_ORDER.get(m, 99))})
    return late


def late_line(entry: dict) -> str:
    sites = util.and_list([site_name(m) for m in entry["sites"]])
    return (f"⚠️ {entry['title']} sold on {site_name(entry['sold_on'])} but is still listed on {sites} — please mark it "
            "sold there.")


def say_late_takedowns(db: Database, now: datetime | None = None, mode: str | None = None,
                       q: quiet.Quiet | None = None) -> list[str]:
    """The 15-minute safety net (WO40): each late sale's line to the group, once (settings `takedown_late:<sale>`).
    WO54 §3: never in the quiet hours or the 30 minutes after them — the take-downs wait for the Mac and are its first
    work at 2:00 PM — unless the owner set `allow_takedowns` (then they run in the quiet hours, and so does this)."""
    now, mode = _clock(now), mode or util.mode()
    if mode != "live":
        return []
    q = q or quiet.read(db)
    if not q.allow_takedowns and quiet.settling(now, q):
        return []
    out = Outbox(now, mode)
    said = []
    with db.tx():
        for entry in late_takedowns(db, now, q):
            if setting(db, LATE_SAID + entry["sale_id"]):
                continue
            put_setting(db, LATE_SAID + entry["sale_id"], iso(now))
            out.group(late_line(entry))
            said.append(entry["sale_id"])
    out.flush()
    return said


def _sold_line(site: str, title: str, price: object, ship_day: date) -> str:
    amount = f" — {util.money(price)}" if util.number(price) is not None else ""
    return f"💰 Sold on {site}: {title}{amount}. Ship by {deadlines.fmt_day(ship_day)}."


# --- WO74 §8 2b / 7b: a site's last warning, an email about the account ------------------------------------------

# 2b (the owner, 2026-12-11): Poshmark sent five "Final notice" emails before its cancellations (Oct 27 – Nov 30), filed
# as OTHER and never said; the Dec 7 restriction followed the last one. Each is said at once, loud, in the group and
# privately — her own listings' sales too (7a: all four cancellations were hers)
FINAL_NOTICE_LINES = {
    "poshmark": "🚨 Poshmark's FINAL NOTICE: {title} — ship it today, or Poshmark cancels it and restricts the account.",
    "depop": "🚨 Depop's LAST CHANCE: {title} — ship it today, or Depop cancels the sale.",
}
FINAL_NOTICE_OTHER = "🚨 {site}'s last warning: {title} — ship it today, or {site} cancels the sale."


def _final_notice(db: Database, mp: str, parsed: dict, subject: str | None, received: datetime, handling: str,
                  out: Outbox) -> dict:
    """The site's last warning before it cancels an unshipped sale: the group's loud line and the private one (with
    the sale it is about, when one of ours is open). Found late (a rule fixed since: `late`) → the private line only."""
    sale, why = _find_sale(db, "SHIPPED", mp, parsed)
    title = parsed.get("title") or (_title(db, sale["item_id"], sale["title_seen"], sale["listing_id"]) if sale
                                    else (subject or "a sale"))
    site = site_name(mp)
    line = FINAL_NOTICE_LINES.get(mp, FINAL_NOTICE_OTHER).format(title=title, site=site)
    if handling in ACTING:
        if sale:
            whose = "her own listing" if not sale["item_id"] else "an agent item"
            sold = parse_time(sale["sold_at"])
            about = (f"{whose}, sold {deadlines.fmt_day(deadlines.local(sold).date())}, ship-by "
                     f"{deadlines.fmt_day(day_of(sale['ship_by']))}" if sold and sale["ship_by"] else whose)
        else:
            about = f"no open sale of ours matches it: {why}"
        if parsed.get("late"):
            out.ops(f"{line} (its email of {local_text(received)}, read late; {about})")
        else:
            out.group(line)
            out.ops(f"{line} ({about})")
    return {"status": "matched" if sale else "unmatched", **({"sale_id": sale["id"]} if sale else {})}


def _account_email(db: Database, mp: str, subject: str | None, received: datetime, handling: str, out: Outbox,
                   late: bool = False, kept: bool = True) -> dict:
    """7b: an email about the account (restricted, reinstated, suspended, a violation, a listing removed) — its text is
    kept 90 days (timers.daily) and ONE private line says it came. Nothing else is done: the account is hers."""
    if handling in ACTING:
        tail = ("its text is kept 90 days" if kept else
                "its text wasn't kept (it came before this rule)" if late else "it came without its text")
        out.ops(f"📧 {site_name(mp)} account email: “{subject or '(no subject)'}” ({local_text(received)}) — {tail}.")
    return {"status": "parsed"}


# --- after a sale: shipped, delivered, cancelled --------------------------------------------------------------------

def _followup(db: Database, kind: str, mp: str, parsed: dict, subject: str | None, received: datetime, handling: str,
              out: Outbox) -> dict:
    sale, why = _find_sale(db, kind, mp, parsed)
    site = site_name(mp)
    if sale is None:
        if handling in ACTING:
            out.ops(f"No sale found for a {kind.lower()} email on {site} ({why}): {subject or '(no subject)'}")
        return {"status": "unmatched", "reason": why}
    changed = apply_followup(db, sale, kind, received, handling, out, quiet=bool(parsed.get("quiet")))
    return {"status": "matched", "sale_id": sale["id"], "changed": changed}


def apply_followup(db: Database, sale: dict, kind: str, at: datetime, handling: str, out: Outbox,
                   quiet: bool = False) -> bool:
    """SHIPPED / DELIVERED / COMPLETED / CANCELLED on this sale; True when it changed anything. WO38: a status the site
    itself shows (`quiet`) is recorded without a word — shipped, delivered and completed; a cancellation is said as an
    email's is. COMPLETED (the buyer accepted it, the order is done) closes the sale like DELIVERED."""
    title = _title(db, sale["item_id"], sale["title_seen"], sale["listing_id"])
    when = iso(at)
    if kind == "SHIPPED":
        changed = bool(db.execute("UPDATE sales SET shipped_at = ? WHERE id = ? AND shipped_at IS NULL", (when, sale["id"])))
        if changed and handling in ACTING and not quiet:
            out.ops(f"Shipped: {title} ({site_name(sale['marketplace'])}).")
        return changed
    if kind in ("DELIVERED", "COMPLETED"):
        return bool(db.execute("UPDATE sales SET delivered_at = COALESCE(delivered_at, ?), "
                               "shipped_at = COALESCE(shipped_at, ?), status = 'done' "
                               "WHERE id = ? AND status NOT IN ('cancelled', 'done')", (when, when, sale["id"])))
    if sale["status"] != "cancelled":
        _cancel(db, sale, title, handling, out, at=at)
        return True
    return False


def _find_sale(db: Database, kind: str, mp: str, parsed: dict) -> tuple[dict | None, str]:
    """The sale a follow-up email is about: its order id; else the open sale of the item its listing / SKU names; else
    the one open sale on this site whose title is close enough. (sale, how) or (None, why not)."""
    if not any(parsed.get(k) for k in ("order_id", "title", "listing_url", "listing_id", "sku")):
        # WO33: an email that names nothing but the buyer (Depop's "Your sale to @x was delivered"): the one open sale
        # on this site, never a guess among several
        rows = db.query("SELECT * FROM sales WHERE marketplace = ? AND status NOT IN ('cancelled', 'done', 'merged') "
                        "ORDER BY sold_at DESC LIMIT 2", (mp,))
        if len(rows) == 1:
            return rows[0], "the only open sale on this site"
        return None, "no order id, title or listing" + (" (several open sales)" if rows else "")
    if parsed.get("order_id"):
        row = db.one("SELECT * FROM sales WHERE marketplace = ? AND order_id = ? AND status <> 'merged' "
                     "ORDER BY created_at DESC LIMIT 1", (mp, parsed["order_id"]))
        if row:
            return row, "order"
    where = FOLLOWUP_OPEN[kind]
    item = match.item_for_sku(db, parsed.get("sku")) or \
        match.item_for_listing(db, mp, parsed.get("listing_id"), parsed.get("listing_url"))
    if item:
        rows = db.query(f"SELECT s.* FROM sales s WHERE s.marketplace = ? AND s.item_id = ? AND {where} "
                        "ORDER BY s.sold_at DESC", (mp, item))
        if len(rows) == 1:
            return rows[0], "listing"
    if parsed.get("title"):
        rows = db.query(f"SELECT s.*, i.title AS item_title FROM sales s LEFT JOIN items i ON i.id = s.item_id "
                        f"WHERE s.marketplace = ? AND {where}", (mp,))
        candidates = [(row["id"], text) for row in rows for text in (row["title_seen"], row["item_title"]) if text]
        sale_id, ambiguous = match.best(parsed["title"], candidates)
        if ambiguous:
            return None, "several open sales have that title"
        if sale_id:
            row = next(r for r in rows if r["id"] == sale_id)
            return {k: row[k] for k in SALE_COLUMNS}, "title"
    return None, "no open sale matches"


def _cancel(db: Database, sale: dict, title: str, handling: str, out: Outbox, at: datetime | None = None) -> None:
    """A cancelled sale: its open take-downs are called off and nothing is relisted. When the item was sold twice and
    the FIRST sale is the one cancelled, the other sale stands: it waits for shipping again and keeps the take-downs of
    the remaining sites. WO74 §8 3: when it was cancelled is kept (`cancelled_at`: the email's or the site's read,
    else now), and a Poshmark cancellation's line carries the 90-day meter (cancelmeter.py)."""
    db.execute("UPDATE sales SET status = 'cancelled', cancelled_at = COALESCE(cancelled_at, ?) WHERE id = ?",
               (iso(at or _clock(None)), sale["id"]))
    site = site_name(sale["marketplace"])
    stands = None
    if sale["item_id"] and sale["status"] != "double_sale":
        stands = db.one("SELECT * FROM sales WHERE item_id = ? AND id <> ? AND status = 'double_sale' "
                        "ORDER BY sold_at, created_at LIMIT 1", (sale["item_id"], sale["id"]))
    unpaid = sale.get("payment") == "unpaid"       # WO68: the eBay buyer never paid (eBay's cancel, or ours)
    if sale["item_id"] and not stands and not sale.get("shipped_at") and not hers(sale["marketplace"], sale["item_id"]):
        # the owner, 2026-11-11: a sale cancelled before it shipped — the item goes back on every site it came down
        # from, by the Mac (GET /tasks "relist"), at each site's last price; never twice (relist done)
        db.execute("UPDATE sales SET relist = 'wanted', relist_why = ?, relist_at = ? WHERE id = ? AND "
                   "(relist IS NULL OR relist = '')", ("unpaid" if unpaid else "cancelled", iso(_clock(None)),
                                                      sale["id"]))
    tasks = db.query(f"SELECT id, marketplace, status FROM delist_tasks WHERE sale_id = ? ORDER BY {TASK_ORDER}",
                     (sale["id"],))
    called_off, kept = [], []
    for task in tasks:
        if task["status"] not in OPEN_TASKS:
            continue
        if stands and task["marketplace"] != stands["marketplace"]:
            db.execute("UPDATE delist_tasks SET sale_id = ? WHERE id = ?", (stands["id"], task["id"]))
            kept.append(site_name(task["marketplace"]))
        else:
            db.execute("UPDATE delist_tasks SET status = 'cancelled', lease_until = NULL WHERE id = ?", (task["id"],))
            called_off.append(site_name(task["marketplace"]))
    if stands:
        db.execute("UPDATE sales SET status = ? WHERE id = ?", ("delisting" if kept else "matched", stands["id"]))
    if handling not in ACTING:
        return
    relisting = bool(sale["item_id"] and not stands and not sale.get("shipped_at")
                     and not hers(sale["marketplace"], sale["item_id"]))
    line = (UNPAID_CANCELLED_LINE.format(title=title) if unpaid and relisting
            else f"↩️ {title}'s sale on {site} was cancelled.")
    if stands:
        line += (f" The {site_name(stands['marketplace'])} sale stands — ship it by "
                 f"{deadlines.fmt_day(day_of(stands['ship_by']))}.")
    if sale["marketplace"] == "poshmark":                     # WO74 §8 3: every Poshmark cancellation shows the meter
        from . import cancelmeter
        line += "\n" + cancelmeter.line(cancelmeter.poshmark(db, at or _clock(None)))
    if not hers(sale["marketplace"], sale["item_id"]):        # WO57: her own eBay sale: the private line only
        out.group(line)
    order = f", order {sale['order_id']}" if sale["order_id"] else ""
    details = [f"Cancelled: {title} on {site} ({sale['id']}{order})."]
    if called_off:
        details.append(f"Take-downs called off: {util.and_list(called_off)}.")
    if kept:
        details.append(f"Take-downs kept for the {site_name(stands['marketplace'])} sale: {util.and_list(kept)}.")
    taken = [site_name(t["marketplace"]) for t in tasks if t["status"] == "done"]
    if unpaid:
        details.append("The buyer never paid (cancelled as “buyer hasn't paid”).")
    if taken and not stands:
        details.append(f"Already taken down on {util.and_list(taken)}" + ("." if relisting else
                                                                          " — relist by hand if wanted."))
    details.append("It goes back on every site it came down from (the Mac relists it)." if relisting
                   else "Nothing is relisted automatically.")
    out.ops(" ".join(details))


def relists(db: Database, mode: str | None = None) -> list[dict]:
    """GET /tasks "relist": the sales whose item the Mac is to put back up — [{sale_id, item_id, marketplace, why}].
    Live only (else [])."""
    if (mode or util.mode()) != "live":
        return []
    return [{"sale_id": r["id"], "item_id": r["item_id"], "marketplace": r["marketplace"], "why": r["relist_why"]}
            for r in db.query("SELECT id, item_id, marketplace, relist_why FROM sales WHERE relist = 'wanted' AND "
                              "item_id IS NOT NULL ORDER BY relist_at, id")]


RETURN_LINE = "{title} is being returned — reply 'back <words>' when it's with you and I'll relist it everywhere."


def note_return(db: Database, sale: dict, out: Outbox) -> bool:
    """A return after it shipped: the item is on its way back to her — never relisted by itself; ONE private line,
    and the sale waits for her "back <words>" (relist = returning)."""
    if not sale.get("item_id") or hers(sale["marketplace"], sale["item_id"]) or sale.get("relist"):
        return False
    db.execute("UPDATE sales SET relist = 'returning', relist_why = 'return', relist_at = ? WHERE id = ? AND "
               "(relist IS NULL OR relist = '')", (iso(_clock(None)), sale["id"]))
    title = _title(db, sale["item_id"], sale["title_seen"], sale["listing_id"])
    out.ops(RETURN_LINE.format(title=title))
    return True


# --- the Mac --------------------------------------------------------------------------------------------------------

def sync(db: Database, body: dict, now: datetime | None = None) -> dict:
    """The Mac's items and listings, {"items": [{id, title, brand, size, price, created_at, updated_at}], "listings":
    [{item_id, marketplace, status, url, listing_id, sku, price, posted_at, updated_at}]}: a record is inserted, or
    replaces the stored one when its updated_at is newer (the same record twice changes nothing; a field it leaves out
    keeps its value). No updated_at = now."""
    now = _clock(now)
    if not isinstance(body, dict):
        raise BadRequest("the body must be a JSON object")
    items, listings = body.get("items") or [], body.get("listings") or []
    changes = body.get("price_changes") or []                     # WO41
    shares = body.get("shares") or []                             # WO45 §3
    if not isinstance(items, list) or not isinstance(listings, list) or not isinstance(changes, list) \
            or not isinstance(shares, list):
        raise BadRequest("items, listings, price_changes and shares must be lists")
    counts = {"items": dict.fromkeys(("inserted", "updated", "unchanged"), 0),
              "listings": dict.fromkeys(("inserted", "updated", "unchanged"), 0)}
    with db.tx():
        for raw in items:
            item_id = _text(raw.get("id")).strip() if isinstance(raw, dict) else ""
            if not item_id:
                raise BadRequest("every item needs an id")
            counts["items"][_upsert(db, "items", {"id": item_id}, raw, ITEM_COLUMNS, now)] += 1
        for raw in listings:
            item_id = _text(raw.get("item_id")).strip() if isinstance(raw, dict) else ""
            marketplace = _text(raw.get("marketplace")).strip().lower() if isinstance(raw, dict) else ""
            if not item_id or not marketplace:
                raise BadRequest("every listing needs an item_id and a marketplace")
            held = db.one("SELECT listing_id, url, former FROM listings WHERE item_id = ? AND marketplace = ?",
                          (item_id, marketplace))
            change = _upsert(db, "listings", {"item_id": item_id, "marketplace": marketplace}, raw, LISTING_COLUMNS, now)
            counts["listings"][change] += 1
            if change == "updated" and held:
                _keep_former(db, item_id, marketplace, held, now)
        if changes:
            counts["price_changes"] = dict.fromkeys(("inserted", "updated", "unchanged"), 0)
        for raw in changes:
            change_id = _text(raw.get("id")).strip() if isinstance(raw, dict) else ""
            if not change_id or not _text(raw.get("item_id")).strip():
                raise BadRequest("every price change needs an id and an item_id")
            counts["price_changes"][_upsert(db, "price_changes", {"id": change_id}, raw, PRICE_COLUMNS, now)] += 1
        if shares:
            counts["shares"] = dict.fromkeys(("inserted", "updated", "unchanged"), 0)
        for raw in shares:
            share_id = _text(raw.get("id")).strip() if isinstance(raw, dict) else ""
            if not share_id:
                raise BadRequest("every share needs an id")
            counts["shares"][_upsert(db, "shares", {"id": share_id}, raw, SHARE_COLUMNS, now)] += 1
        # WO40: a listing that reaches the mirror after its item sold (posted, or posted again) gets its take-down
        for item_id in sorted({_text(r.get("item_id")).strip() for r in listings
                               if _text(r.get("status")).strip().lower() == "posted"}):
            ensure_takedowns(db, item_id, now, util.mode())
    _ebay_kick(db, now, util.mode())          # WO57: an eBay listing synced after its item sold comes down at once
    return counts


def _upsert(db: Database, table: str, key: dict, raw: dict, columns: tuple, now: datetime) -> str:
    """"inserted" | "updated" | "unchanged" (stored as new or newer). `table` and `columns` are this module's own."""
    updated = iso(parse_time(raw.get("updated_at")) or now)
    values = {column: _column(column, raw[column]) for column in columns if column in raw}
    names = [*key, *values, "updated_at"]
    added = db.execute(f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join('?' * len(names))}) "
                       f"ON CONFLICT ({', '.join(key)}) DO NOTHING", (*key.values(), *values.values(), updated))
    if added:
        return "inserted"
    sets = ", ".join(f"{column} = ?" for column in [*values, "updated_at"])
    where = " AND ".join(f"{column} = ?" for column in key)
    changed = db.execute(f"UPDATE {table} SET {sets} WHERE {where} AND (updated_at IS NULL OR updated_at < ?)",
                         (*values.values(), updated, *key.values(), updated))
    return "updated" if changed else "unchanged"


def _keep_former(db: Database, item_id: str, marketplace: str, held: dict, now: datetime) -> None:
    """WO71: the Mac's row names another listing than it did — or none: a relist deleted the old listing and the new
    one is on its way (posted A → queued, no address → posted B). The address it held goes into `former`, so a late
    sale email or order that names the OLD listing still finds the item (match.item_for_listing) and the new listing
    comes down with the others (`_posted_again`). The same listing written another way (its id filled in, another
    slug before the same id) is no change; a listing the row holds again is no longer a former one. `until`: when the
    row stopped holding it, by the Mac's own record of the change."""
    row = db.one("SELECT listing_id, url, updated_at FROM listings WHERE item_id = ? AND marketplace = ?",
                 (item_id, marketplace))
    old = match.listing_ids(marketplace, held["listing_id"], held["url"])
    new = match.listing_ids(marketplace, row["listing_id"], row["url"]) if row else set()

    def names(entry: dict) -> set[str]:
        return match.listing_ids(marketplace, entry.get("listing_id"), entry.get("url"))
    before = match.former(held["former"])
    kept = [entry for entry in before if not names(entry) & new]
    if old and not old & new:
        kept = [entry for entry in kept if not names(entry) & old]
        kept.append({"listing_id": held["listing_id"], "url": held["url"],
                     "until": iso(parse_time((row or {}).get("updated_at")) or now)})
    if kept != before:
        db.execute("UPDATE listings SET former = ? WHERE item_id = ? AND marketplace = ?",
                   (_dumps(kept[-match.FORMER_KEPT:]) if kept else None, item_id, marketplace))


def _column(column: str, value: object) -> object:
    if column in NUMBERS:
        return util.number(value)
    if column in INTEGERS:
        try:
            return int(value) if value is not None else None
        except (TypeError, ValueError):
            return None
    if column in TIMES:
        moment = parse_time(value)
        return iso(moment) if moment else None
    if value is None:
        return None
    text = _text(value).strip()[:2000]
    return text.lower() if column == "status" else text


def take_tasks(db: Database, sites: list[str], now: datetime | None = None, mode: str | None = None) -> list[dict]:
    """The take-downs the Mac should do now on `sites`: pending ones, and running ones whose lease ran out; each is
    leased for 10 minutes (status running). Outside live mode none (nothing is taken down in replay or off).
    WO57: `sites` may name eBay, but an eBay take-down is never the Mac's — thrift-api ends the eBay listing itself
    (ebay.run_takedowns); only the safety net's "repost" of an eBay row is handed out."""
    now, mode = _clock(now), mode or util.mode()
    sites = [s for s in sites if s in util.SITES]
    if mode != "live" or not sites:
        return []
    marks = ", ".join("?" * len(sites))
    until = iso(now + LEASE)
    taken = []
    with db.tx():
        rows = db.query(
            "SELECT t.id, t.sale_id, t.item_id, t.marketplace, t.listing_url, t.attempts, l.listing_id, "
            "COALESCE(t.kind, 'delist') AS kind, "
            "COALESCE(i.title, s.title_seen) AS title FROM delist_tasks t "
            "LEFT JOIN items i ON i.id = t.item_id LEFT JOIN sales s ON s.id = t.sale_id "
            "LEFT JOIN listings l ON l.item_id = t.item_id AND l.marketplace = t.marketplace "
            f"WHERE t.marketplace IN ({marks}) AND (t.marketplace <> 'ebay' OR COALESCE(t.kind, 'delist') = 'repost') "
            "AND (t.status = 'pending' OR (t.status = 'running' "
            f"AND (t.lease_until IS NULL OR t.lease_until < ?))) ORDER BY t.created_at, {SITE_SORT.format('t.')}, t.id",
            (*sites, iso(now)))
        for row in rows:
            leased = db.execute("UPDATE delist_tasks SET status = 'running', lease_until = ? WHERE id = ? AND (status = "
                                "'pending' OR (status = 'running' AND (lease_until IS NULL OR lease_until < ?)))",
                                (until, row["id"], iso(now)))
            if leased:
                taken.append({**row, "attempts": int(row["attempts"] or 0), "title": row["title"] or "an item",
                              "lease_until": until})
    return taken


def task_result(db: Database, task_id: str, result: str, error: str | None = None, evidence: str | None = None,
                now: datetime | None = None, mode: str | None = None, manual: bool = False) -> dict:
    """The Mac's answer for one take-down: done (the listing is delisted here), not_found, or failed — tried again up
    to 3 attempts, then the owner is asked to mark it sold by hand; `manual` (the Mac doesn't automate that site yet)
    asks at once. A repeated answer changes nothing ("changed": false). When every take-down of a sale is done or
    not found, the group hears "✓ <title> taken down on A and B."."""
    now, mode = _clock(now), mode or util.mode()
    if result not in RESULTS:
        raise BadRequest("result is done, not_found, failed or sold")
    error = _text(error).strip()[:1000] or None
    evidence = _text(evidence).strip()[:2000] or None
    out = Outbox(now, mode)
    with db.tx():
        task = db.one("SELECT * FROM delist_tasks WHERE id = ?", (task_id,))
        if task is None:
            raise NotFound("no such task")
        accepts = {"done": ("pending", "running", "failed"), "not_found": ("pending", "running", "failed"),
                   "sold": ("pending", "running", "failed"),
                   "failed": ("pending", "running") if manual else ("running",)}[result]
        attempts = int(task["attempts"] or 0)
        if task["status"] not in accepts:
            return {"id": task_id, "status": task["status"], "attempts": attempts, "changed": False}
        sale = db.one("SELECT title_seen, listing_id FROM sales WHERE id = ?", (task["sale_id"],)) or {}
        title = _title(db, task["item_id"], sale.get("title_seen"), sale.get("listing_id"))
        site = site_name(task["marketplace"])
        if (task["kind"] if "kind" in task.keys() else None) == "repost":   # WO45 §7: the safety net's one retry
            status = "done" if result in ("done", "sold") else result        # the Mac answered: nothing else changes
            db.execute("UPDATE delist_tasks SET status = ?, done_at = ?, lease_until = NULL, last_error = ? WHERE id = ?",
                       (status, iso(now), error, task_id))
            return {"id": task_id, "status": status, "attempts": attempts, "changed": True}
        if result == "done":
            status = "done"
            db.execute("UPDATE delist_tasks SET status = 'done', done_at = ?, lease_until = NULL, last_error = NULL, "
                       "evidence = COALESCE(?, evidence) WHERE id = ?", (iso(now), evidence, task_id))
            db.execute("UPDATE listings SET status = 'delisted', updated_at = ? WHERE item_id = ? AND marketplace = ?",
                       (iso(now), task["item_id"], task["marketplace"]))
        elif result == "sold":                # WO33: Depop shows it sold already — nothing deleted: sold twice
            status = "sold"
            db.execute("UPDATE delist_tasks SET status = 'sold', done_at = ?, lease_until = NULL, "
                       "evidence = COALESCE(?, evidence) WHERE id = ?", (iso(now), evidence, task_id))
            db.execute("UPDATE listings SET status = 'sold', updated_at = ? WHERE item_id = ? AND marketplace = ?",
                       (iso(now), task["item_id"], task["marketplace"]))
            first = db.one("SELECT marketplace FROM sales WHERE id = ?", (task["sale_id"],)) or {}
            _sold_twice(db, out, task["item_id"], title, site_name(first.get("marketplace") or ""), site, now)
        elif result == "not_found":
            status = "not_found"
            db.execute("UPDATE delist_tasks SET status = 'not_found', done_at = ?, lease_until = NULL, last_error = ?, "
                       "evidence = COALESCE(?, evidence) WHERE id = ?", (iso(now), error, evidence, task_id))
            out.ops(f"Take-down: {title} wasn't found on {site} ({task_id})" + (f": {error}" if error else "") + ".")
        else:
            attempts += 0 if manual else 1        # a manual take-down was never tried
            final = manual or attempts >= MAX_ATTEMPTS
            status = "failed" if final else "pending"
            db.execute("UPDATE delist_tasks SET status = ?, attempts = ?, last_error = ?, evidence = COALESCE(?, evidence), "
                       "lease_until = NULL, done_at = ? WHERE id = ?",
                       (status, attempts, error, evidence, iso(now) if final else None, task_id))
            if final:
                out.group(f"Couldn't take {title} down on {site} — please mark it sold there.")
                why = "not automated on this site yet" if manual else f"failed {attempts} times"
                out.ops(f"Take-down of {title} on {site} left to the owner ({task_id}, {why})"
                        + (f": {error}" if error else "") + ".")
        _after_task(db, task["sale_id"], out)
    out.flush()
    return {"id": task_id, "status": status, "attempts": attempts, "changed": True}


def _sold_twice(db: Database, out: Outbox, item_id: str | None, title: str, first: str, second: str,
                now: datetime) -> None:
    """ONE "⚠️ Sold twice" line per item, whoever noticed first — the sale emails, or the Mac finding Depop's listing
    sold already (WO33)."""
    key = f"sold_twice:{item_id}"
    if item_id and setting(db, key):
        return
    if item_id:
        put_setting(db, key, iso(now))
    if POSHMARK_SITE in (first, second) and first != second:
        # WO74 §8 1d (the owner, 2026-12-11): her Poshmark account is the one at risk — a cancelled Poshmark order can
        # restrict it — so the Poshmark order is shipped and the other site's is cancelled, whichever came first
        other = second if first == POSHMARK_SITE else first
        out.group(f"⚠️ Sold twice: {title} sold on {first} and {second}. Ship the Poshmark order and cancel the "
                  f"{other} one in its app — a cancelled Poshmark order can restrict her account.")
        return
    out.group(f"⚠️ Sold twice: {title} sold on {first} and {second}. Cancel the {second} order in its app.")


POSHMARK_SITE = site_name("poshmark")


def _after_task(db: Database, sale_id: str, out: Outbox) -> None:
    """Once none of the sale's take-downs is open: the sale is no longer delisting, and when every one was done or not
    found (none left to the owner), the group hears that the item is down everywhere."""
    tasks = db.query("SELECT marketplace, status FROM delist_tasks WHERE sale_id = ?", (sale_id,))
    if not tasks or any(task["status"] in OPEN_TASKS for task in tasks):
        return
    sale = db.one("SELECT * FROM sales WHERE id = ?", (sale_id,))
    if sale is None:
        return
    if sale["status"] == "delisting":
        db.execute("UPDATE sales SET status = 'matched' WHERE id = ?", (sale_id,))
    if sale["status"] != "cancelled" and all(task["status"] in ("done", "not_found") for task in tasks):
        sites = [site_name(t["marketplace"]) for t in sorted(tasks, key=lambda t: util.SITE_ORDER.get(t["marketplace"], 99))]
        title = _title(db, sale["item_id"], sale["title_seen"], sale["listing_id"])
        out.group(f"✓ {title} taken down on {util.and_list(sites)}.")


def mac_event(db: Database, body: dict, now: datetime | None = None, mode: str | None = None) -> dict:
    """{"kind": "shipped", "words": "lacoste tee"}: the one open sale (not shipped, not cancelled / double / done) whose
    title has all the words is shipped now — "matched" is its id, else null and "reason" says why.
    {"kind": "sold_found", "marketplace", "listing_id" (or "listing_url"), "item_id", "title", "price", "sold_at"}: a
    sale the Mac saw on a marketplace, handled like a SALE email whose message_id is "mac:<marketplace>:<listing_id>".
    {"kind": "not_for_sale", "item_id", "marketplace", "url"}: take-downs elsewhere, no sale (_mac_not_for_sale)."""
    now, mode = _clock(now), mode or util.mode()
    if not isinstance(body, dict):
        raise BadRequest("the body must be a JSON object")
    kind = _text(body.get("kind")).strip().lower()
    if kind == "shipped":
        return _mac_shipped(db, body.get("words"), now, mode)
    if kind == "cancelled":
        return _mac_cancelled(db, body.get("words"), now, mode)
    if kind == "back":
        return _mac_back(db, body.get("words"), now, mode)
    if kind == "relisted":
        return _mac_relisted(db, body.get("sale_id"), body.get("sites"))
    if kind == "sold_found":
        return _mac_sold_found(db, body, now, mode)
    if kind == "not_for_sale":
        return _mac_not_for_sale(db, body, now, mode)
    raise BadRequest("kind is shipped, cancelled, back, relisted, sold_found or not_for_sale")


def _mac_not_for_sale(db: Database, body: dict, now: datetime, mode: str) -> dict:
    """{"kind": "not_for_sale", "item_id", "marketplace", "url"}: the item's page on `marketplace` says it is no longer
    for sale (the Mac's go-live check), so it comes down everywhere else — a take-down without a sale (sale_id NULL)
    for every other site where its listing is posted and which has no take-down for it yet (a cancelled one aside). No
    sale is recorded and nothing is said: the Mac sends its own summary. Live only."""
    item_id = _text(body.get("item_id")).strip()
    marketplace = _text(body.get("marketplace")).strip().lower()
    if not item_id:
        raise BadRequest("item_id is required")
    if marketplace not in _sites(db):
        raise BadRequest("marketplace is poshmark, depop or vinted")
    if mode != "live":
        return {"tasks": 0, "task_ids": [], "mode": mode}
    with db.tx():
        created = _create_tasks(db, None, item_id, marketplace, now,
                                skip=("pending", "running", "done", "failed", "not_found"))
    _ebay_kick(db, now, mode)
    return {"tasks": len(created), "task_ids": [t["id"] for t in created], "mode": mode}


def _sites(db: Database) -> tuple[str, ...]:
    """The marketplaces the Mac may speak of: the three — and eBay once it is on (WO57, ebay.on)."""
    from . import ebay
    return ebay.sites(db)


def _open_by_words(db: Database, words: object) -> tuple[list[dict], list[str]]:
    """The open sales (not shipped, not cancelled / double / done / merged) whose title has all the words."""
    text = " ".join(words) if isinstance(words, list) else _text(words)
    wanted = re.findall(r"[a-z0-9]+", text.lower())
    if not wanted:
        raise BadRequest("words is required")
    rows = db.query("SELECT s.id, s.marketplace, s.title_seen, i.title AS item_title FROM sales s "
                    "LEFT JOIN items i ON i.id = s.item_id WHERE s.shipped_at IS NULL "
                    "AND s.status NOT IN ('cancelled', 'double_sale', 'done', 'merged') ORDER BY s.sold_at")
    return [row for row in rows if any(all(w in title.lower() for w in wanted)
                                       for title in (row["item_title"], row["title_seen"]) if title)], wanted


def _no_one(hits: list[dict], wanted: list[str]) -> dict:
    reason = (f"no open sale's title has all of: {' '.join(wanted)}" if not hits
              else f"{len(hits)} open sales match: add a word")
    return {"status": "no_match" if not hits else "ambiguous", "matched": None, "title": None, "reason": reason,
            "candidates": [{"sale_id": r["id"], "title": r["item_title"] or r["title_seen"],
                            "marketplace": r["marketplace"]} for r in hits]}


def _mac_cancelled(db: Database, words: object, now: datetime, mode: str) -> dict:
    """WO65: her "cancelled <title words>" — the one open sale whose title has all the words is cancelled at once,
    as a cancellation email does (its take-downs called off, nothing relisted, the ↩️ line); off the shipping list."""
    hits, wanted = _open_by_words(db, words)
    if len(hits) != 1:
        return _no_one(hits, wanted)
    sale = db.one("SELECT * FROM sales WHERE id = ?", (hits[0]["id"],))
    title = _title(db, sale["item_id"], sale["title_seen"], sale["listing_id"])
    out = Outbox(now, mode)
    with db.tx():
        _cancel(db, sale, title, "live" if mode == "live" else mode, out)
    out.flush()
    return {"status": "cancelled", "matched": sale["id"], "title": title, "marketplace": sale["marketplace"]}


def _mac_back(db: Database, words: object, now: datetime, mode: str) -> dict:
    """Her "back <title words>": the returned item is with her again — the one sale being returned (else the one of
    ours cancelled or done in 60 days) whose title has all the words is relisted everywhere, as a cancellation is."""
    text = " ".join(words) if isinstance(words, list) else _text(words)
    wanted = re.findall(r"[a-z0-9]+", text.lower())
    if not wanted:
        raise BadRequest("words is required")

    def hits(where: str, params: tuple) -> list[dict]:
        rows = db.query("SELECT s.*, i.title AS item_title FROM sales s LEFT JOIN items i ON i.id = s.item_id "
                        f"WHERE s.item_id IS NOT NULL AND {where} ORDER BY s.sold_at DESC", params)
        return [r for r in rows if any(all(w in t.lower() for w in wanted) for t in (r["item_title"], r["title_seen"])
                                       if t)]
    found = hits("s.relist = 'returning'", ()) or hits(
        "s.status IN ('cancelled', 'done') AND (s.relist IS NULL OR s.relist = '') AND s.sold_at >= ?",
        (iso(now - timedelta(days=60)),))
    if len(found) != 1:
        return _no_one(found, wanted)
    sale = found[0]
    with db.tx():
        db.execute("UPDATE sales SET relist = 'wanted', relist_why = 'back', relist_at = ? WHERE id = ?",
                   (iso(now), sale["id"]))
    title = sale["item_title"] or sale["title_seen"]
    return {"status": "relisting", "matched": sale["id"], "title": title, "marketplace": sale["marketplace"]}


def _mac_relisted(db: Database, sale_id: object, sites: object = None) -> dict:
    """The Mac's word: the item of this sale is back up everywhere it could be — never asked for again."""
    sid = _text(sale_id).strip()
    if not sid:
        raise BadRequest("sale_id is required")
    changed = db.execute("UPDATE sales SET relist = 'done' WHERE id = ? AND relist = 'wanted'", (sid,))
    return {"status": "done" if changed else "not wanted", "sale_id": sid}


LIST_NUMBERS = "ship_list_numbers"     # WO66: settings — the last 9 PM list's numbering (shiplist.night_list writes it)
NUMBERED = re.compile(r"(?:#?\s*\d+|,|&|\band\b|\s)+", re.IGNORECASE)


def numbered(words: object) -> list[int] | str | None:
    """WO66: her "shipped 1 3 5" / "shipped 1, 3" / "shipped #2" / "shipped all" — the numbers of the last list (a list
    of ints), "all", or None (title words)."""
    text = (" ".join(words) if isinstance(words, list) else _text(words)).strip()
    if text.lower() == "all":
        return "all"
    if text and NUMBERED.fullmatch(text) and re.search(r"\d", text):
        return [int(n) for n in dict.fromkeys(re.findall(r"\d+", text))]
    return None


def _mac_shipped_numbers(db: Database, which: list[int] | str, now: datetime, mode: str) -> dict:
    """WO66: the packages of the LAST list sent, by their numbers (or "all": its to-ship packages, never the 📮 block's)
    — each of their sales shipped now, as a "shipped <words>" reply does; ONE group line naming them. A number the list
    didn't have → nothing marked, the `say` line (the Mac posts it as its reply)."""
    try:
        last = json.loads(setting(db, LIST_NUMBERS) or "null")
    except ValueError:
        last = None
    if not isinstance(last, dict):
        return {"status": "no_match", "matched": None, "title": None,
                "say": "No shipping list has gone out yet — reply “shipped <words>” instead."}
    packages = {str(k): list(v) for k, v in (last.get("packages") or {}).items() if isinstance(v, list)}
    day = day_of(last.get("day")) if last.get("day") else None
    named = ("tonight's list" if day == deadlines.local(now).date()
             else f"the list of {deadlines.fmt_day(day)}" if day else "the last list")
    if which == "all":
        chosen = [n for n in sorted(packages, key=int)]
    else:
        chosen = [str(n) for n in which]
        missing = [n for n in chosen if n not in packages]
        if missing:
            had = (f"it had 1–{len(packages)}" if len(packages) > 1 else "it had only 1" if packages
                   else "it had nothing to ship")
            return {"status": "no_match", "matched": None, "title": None,
                    "say": f"No {', '.join(missing)} on {named} ({had}) — nothing marked."}
    if not chosen:
        return {"status": "no_match", "matched": None, "title": None,
                "say": f"{named[0].upper()}{named[1:]} had nothing to ship — nothing marked."}
    ids = [sid for n in chosen for sid in packages[n]]
    out = Outbox(now, mode)
    matched, titles = [], []
    with db.tx():
        for sid in ids:
            row = db.one("SELECT s.id, s.status, s.shipped_at, s.title_seen, i.title AS item_title FROM sales s "
                         "LEFT JOIN items i ON i.id = s.item_id WHERE s.id = ?", (sid,))
            if row is None or row["status"] in ("cancelled", "double_sale", "merged"):
                continue                                   # gone from the list since (cancelled): not shipped
            db.execute("UPDATE sales SET shipped_at = ? WHERE id = ? AND shipped_at IS NULL", (iso(now), sid))
            matched.append(sid)                            # one closed before counts as done: named too
            titles.append(row["item_title"] or row["title_seen"] or "an item")
        if titles:
            out.group(f"✓ Marked shipped: {' · '.join(titles)}")
    out.flush()
    if not matched:
        return {"status": "no_match", "matched": None, "title": None,
                "say": f"Nothing on {named} could be marked — those sales were cancelled since."}
    return {"status": "shipped", "matched": matched, "titles": titles, "title": " · ".join(titles),
            "numbers": [int(n) for n in chosen]}


def _mac_shipped(db: Database, words: object, now: datetime, mode: str) -> dict:
    if (which := numbered(words)) is not None:
        return _mac_shipped_numbers(db, which, now, mode)
    hits, wanted = _open_by_words(db, words)
    if len(hits) != 1:
        return _no_one(hits, wanted)
    sale = hits[0]
    title = sale["item_title"] or sale["title_seen"]
    out = Outbox(now, mode)
    with db.tx():
        db.execute("UPDATE sales SET shipped_at = ? WHERE id = ? AND shipped_at IS NULL", (iso(now), sale["id"]))
        out.group(f"✓ Marked shipped: {title}")
    out.flush()
    return {"status": "shipped", "matched": sale["id"], "title": title, "marketplace": sale["marketplace"]}


def _mac_sold_found(db: Database, body: dict, now: datetime, mode: str) -> dict:
    marketplace = _text(body.get("marketplace")).strip().lower()
    if marketplace not in _sites(db):
        raise BadRequest("marketplace is poshmark, depop or vinted")
    url = _text(body.get("listing_url")).strip() or None
    listing_id = _text(body.get("listing_id")).strip() or emails.listing_id_from_url(marketplace, url)
    if not listing_id:
        raise BadRequest("listing_id (or a listing_url with one) is required")
    message_id = f"{MAC_PREFIX}{marketplace}:{listing_id}"
    sold_at = parse_time(body.get("sold_at")) or now
    facts = {"title": _text(body.get("title")).strip() or None, "listing_url": url, "listing_id": listing_id,
             "sku": _text(body.get("item_id") or body.get("sku")).strip() or None,
             "price": util.number(body.get("price")), "order_id": _text(body.get("order_id")).strip() or None,
             "sold_at": iso(sold_at)}
    event = {"message_id": message_id, "thread_id": None, "marketplace": marketplace, "kind": "SALE",
             "subject": "found sold by the Mac", "received_at": iso(sold_at), "parsed_json": _dumps(facts),
             "raw_text": None}
    base = {"message_id": message_id, "kind": "SALE", "marketplace": marketplace}
    if db.one("SELECT message_id FROM email_events WHERE message_id = ?", (message_id,)):
        return {**base, "status": "duplicate"}
    if mode == "off":
        if not _insert_event(db, event, "new", now):
            return {**base, "status": "duplicate"}
        return {**base, "status": "new", "handling": "off"}
    return _process(db, event, now, mode, fresh=True)


# WO54 §3: the Mac's heartbeat carries its quiet hours (with the sites, form checks and alarms); a beat cut at 4000
# characters was JSON no reader could parse, and the quiet hours (with all the rest) fell back to the defaults
INFO_MAX = 16_000


def heartbeat(db: Database, source: object, info: object = None, now: datetime | None = None,
              mode: str | None = None) -> dict:
    """A reader's or the Mac's sign of life, answered with the mode and go_live_at (the Mac reconciles once per
    go_live_at it sees; in live mode a heartbeat is a live call and sets it when missing)."""
    now, mode = _clock(now), mode or util.mode()
    source = _text(source).strip()[:64]
    if not source:
        raise BadRequest("source is required")
    db.execute("INSERT INTO heartbeats (source, last_seen, info) VALUES (?, ?, ?) "
               "ON CONFLICT (source) DO UPDATE SET last_seen = excluded.last_seen, info = excluded.info",
               (source, iso(now), None if info is None else _dumps(info)[:INFO_MAX]))
    if mode == "live":
        go_live(db, now)
    return {"ok": True, "status": "ok", "source": source, "last_seen": iso(now), "mode": mode,
            "go_live_at": setting(db, "go_live_at")}


def sold_items(db: Database, now: datetime | None = None, mode: str | None = None) -> list[str]:
    """The items with a sale that stands (not cancelled) whose email came after go_live_at, in the last 30 days — the
    Mac skips their still-queued listings. Live only (else []).
    WO71: the queued row of a listing being posted again (a relist: the old one deleted, the new one on its way) is
    skipped the same way — a sale that came while it waited must stop it. So a sale whose item is back with her and
    relisted (a return, her "back <words>": `relist` wanted / done) no longer stands here: its queued rows are the
    relist itself."""
    now, mode = _clock(now), mode or util.mode()
    if mode != "live":
        return []
    since = max(go_live(db, now), now - timedelta(days=30))
    rows = db.query("SELECT DISTINCT s.item_id FROM sales s JOIN email_events e ON e.message_id = s.message_id "
                    f"WHERE s.item_id IS NOT NULL AND s.status NOT IN ('cancelled', 'merged') AND {NOT_RELISTED} "
                    "AND e.received_at >= ? ORDER BY s.item_id",
                    (iso(since),))
    return [row["item_id"] for row in rows]


def sold_sites(db: Database, now: datetime | None = None, mode: str | None = None) -> list[dict]:
    """The same sales as `sold_items`, each with the site it sold ON — {"item", "site"} — whose own listing the Mac
    then holds as sold (2026-10-27: a sold Depop listing just leaves Depop's shop data, so the photo check never saw it
    sold: the UGG Chestnut's and the Nike tee's Depop rows stayed 'posted' on the Mac, and 'go titles' tried to edit
    the Nike's sold listing). Live only (else [])."""
    now, mode = _clock(now), mode or util.mode()
    if mode != "live":
        return []
    since = max(go_live(db, now), now - timedelta(days=30))
    rows = db.query("SELECT DISTINCT s.item_id, s.marketplace FROM sales s JOIN email_events e ON e.message_id = "
                    "s.message_id WHERE s.item_id IS NOT NULL AND s.status NOT IN ('cancelled', 'merged') "
                    f"AND {NOT_RELISTED} AND e.received_at >= ? ORDER BY s.item_id, s.marketplace", (iso(since),))
    return [{"item": row["item_id"], "site": row["marketplace"]} for row in rows]


# --- the owner's and the developer's views ---------------------------------------------------------------------------

def sales_list(db: Database, state: str = "open") -> list[dict]:
    """The sales, newest first, each with "title" (the item's, else the email's), its take-downs and (WO72) the last
    status its site gave: open (not shipped, not cancelled or done), unmatched, all, or — WO72 — unsettled (the ones
    the Mac keeps an eye on, `SALE_LISTS`), each also with its listing's address and its order row's status
    (`_watched`)."""
    state = (state or "open").strip().lower()
    if state not in SALE_LISTS:
        raise BadRequest("state is open, unmatched, unsettled or all")
    rows = db.query(f"SELECT s.*, i.title AS item_title FROM sales s LEFT JOIN items i ON i.id = s.item_id "
                    f"WHERE {SALE_LISTS[state]} ORDER BY s.sold_at DESC, s.created_at DESC")
    tasks: dict[str, list] = {}
    for task in db.query("SELECT id, sale_id, marketplace, status, attempts, last_error FROM delist_tasks "
                         f"ORDER BY {TASK_ORDER}"):
        tasks.setdefault(task["sale_id"], []).append({k: task[k] for k in ("id", "marketplace", "status", "attempts",
                                                                           "last_error")})
    out = [{**{k: row[k] for k in SALE_COLUMNS}, "title": row["item_title"] or row["title_seen"],
            "tasks": tasks.get(row["id"], [])} for row in rows]
    return _watched(db, out) if state == "unsettled" else out


def _watched(db: Database, sales: list[dict]) -> list[dict]:
    """WO72, GET /sales?state=unsettled: each sale with `listing_url` — the listing that sold: the sale's own (its
    email's address, else its listing id by a verified form), else the item's listing on that site (never one the
    item's row holds since a relist, when the sale names an older one) — and `order_status` / `order_seen_at`: its
    order row's status and last sighting (the row seen last when it has several), null without one."""
    from . import shiplist                          # the list's own address rules (shiplist imports this module)
    if not sales:
        return sales
    extra = {r["id"]: r for r in db.query(
        "SELECT s.id, e.parsed_json, l.url AS held_url, l.former AS held_before FROM sales s LEFT JOIN email_events e "
        "ON e.message_id = s.message_id LEFT JOIN listings l ON l.item_id = s.item_id AND l.marketplace = s.marketplace "
        f"WHERE {SALE_LISTS['unsettled']}")}
    seen: dict[str, dict] = {}
    for row in db.query("SELECT sale_id, status, last_seen FROM orders WHERE sale_id IS NOT NULL ORDER BY last_seen"):
        seen[row["sale_id"]] = row                  # the last seen wins
    for sale in sales:
        site, more = str(sale["marketplace"] or "").lower(), extra.get(sale["id"]) or {}
        parsed = _loads(more.get("parsed_json")) or {}
        sold_id = sale["listing_id"] or parsed.get("listing_id")
        url = shiplist.listing_url(site, None, parsed.get("listing_url"), sold_id)
        if url is None and not (sold_id and str(sold_id).strip().lower() in match.former_ids(site,
                                                                                           more.get("held_before"))):
            url = shiplist.listing_url(site, more.get("held_url"), None, None)
        order = seen.get(sale["id"]) or {}
        sale.update(listing_url=url, order_status=order.get("status"), order_seen_at=order.get("last_seen"))
    return sales


def match_sale(db: Database, sale_id: str, item_id: object, now: datetime | None = None,
               mode: str | None = None) -> dict:
    """The developer's match of a sale to an item (an unmatched one, or a wrong match without take-downs): matched,
    or double_sale when the item already sold elsewhere; live and not history, the take-downs as for a SALE email."""
    now, mode = _clock(now), mode or util.mode()
    item_id = _text(item_id).strip()
    if not item_id:
        raise BadRequest("item_id is required")
    out = Outbox(now, mode)
    with db.tx():
        sale = db.one("SELECT * FROM sales WHERE id = ?", (sale_id,))
        if sale is None:
            raise NotFound("no such sale")
        item = db.one("SELECT id, title FROM items WHERE id = ?", (item_id,))
        if item is None:
            raise NotFound("no such item")
        task_ids = [t["id"] for t in db.query(f"SELECT id FROM delist_tasks WHERE sale_id = ? ORDER BY {TASK_ORDER}",
                                              (sale_id,))]
        if sale["item_id"] == item_id:
            return {"sale_id": sale_id, "item_id": item_id, "status": sale["status"], "tasks": task_ids, "changed": False}
        if task_ids:
            raise Conflict("this sale already has take-down tasks")
        status = sale["status"]
        first = _sale_elsewhere(db, item_id, sale["marketplace"], exclude=sale_id)
        if status in ("new", "unmatched", "matched", "double_sale"):
            status = "double_sale" if first else "matched"
        db.execute("UPDATE sales SET item_id = ?, status = ? WHERE id = ?", (item_id, status, sale_id))
        if mode == "off":
            handling = "off"
        elif mode == "replay":
            handling = "replay"
        else:
            handling = "history" if (parse_time(sale["sold_at"]) or now) < go_live(db, now) else "live"
        tasks = []
        if status == "matched" and handling == "live":
            tasks = _create_tasks(db, sale_id, item_id, sale["marketplace"], now)
            if tasks:
                status = "delisting"
                db.execute("UPDATE sales SET status = 'delisting' WHERE id = ?", (sale_id,))
        site, title = site_name(sale["marketplace"]), item["title"] or item_id
        if status == "double_sale" and handling in ACTING:
            _sold_twice(db, out, item_id, title, site_name(first["marketplace"]), site, now)
        downs = f"; take-downs: {util.and_list([site_name(t['marketplace']) for t in tasks])}" if tasks else ""
        out.ops(f"Matched the {site} sale {sale_id} to {title} ({status}){downs}.")
    out.flush()
    _ebay_kick(db, now, mode)
    return {"sale_id": sale_id, "item_id": item_id, "status": status, "tasks": [t["id"] for t in tasks], "changed": True}


def health(db: Database, now: datetime | None = None, mode: str | None = None) -> dict:
    """The database answers; the mode; each heartbeat's last time; the counts worth a look."""
    now, mode = _clock(now), mode or util.mode()
    db.one("SELECT 1 AS ok")

    def count(sql: str) -> int:
        return int(db.one(sql)["n"])
    return {"ok": True, "db": "ok", "mode": mode,
            "heartbeats": {row["source"]: row["last_seen"]
                           for row in db.query("SELECT source, last_seen FROM heartbeats ORDER BY source")},
            "open_sales": count("SELECT COUNT(*) AS n FROM sales WHERE shipped_at IS NULL "
                                "AND status NOT IN ('cancelled', 'merged')"),
            "unmatched_sales": count("SELECT COUNT(*) AS n FROM sales WHERE status = 'unmatched'"),
            "open_tasks": count("SELECT COUNT(*) AS n FROM delist_tasks WHERE status IN ('pending', 'running')"),
            "failed_emails": count("SELECT COUNT(*) AS n FROM email_events WHERE status = 'failed'"),
            "go_live_at": setting(db, "go_live_at"), "now": iso(now),
            "quiet": quiet.describe(now, quiet.read(db)),       # WO54 §3: the quiet hours as thrift-api knows them
            "unpaid": _unpaid_status(db, now),                  # WO68: our eBay orders not paid yet
            "poshmark_hidden": _hidden_status(db, now)}         # WO74 §9: the evening list (its last day)


def _hidden_status(db: Database, now: datetime) -> dict:
    from . import poshhidden
    episode = poshhidden.episode(db)
    return {"open": poshhidden.open_now(episode, now), "said_on": setting(db, poshhidden.SAID),
            "since": iso(episode["since"]) if episode else None}


def _unpaid_status(db: Database, now: datetime) -> dict:
    from . import unpaid
    return unpaid.status(db, now)


def dashboard_data(db: Database, now: datetime | None = None) -> dict:
    """The snapshot dashboard.render reads: every item with its listings and its sale (the one that stands — a cancelled
    or a double sale only when there is no other), the number of unmatched sales, the time. WO38: a sale that is none
    of our items (something listed by hand) is a row of its own too — its title as the site gave it, no listings — so
    every sale's shipping state shows and "to ship" counts it."""
    now = _clock(now)
    items = {row["id"]: {**{k: row[k] for k in ("id", "title", "price", "created_at")}, "listings": {}, "sale": None,
                         "drops": _drops(row, now)}
             for row in db.query("SELECT id, title, price, created_at, all_live_at, drop_stage, next_drop_at, no_drop "
                                 "FROM items ORDER BY created_at, id")}
    # WO71: a relist deletes the listing and posts a new one at her own price — what was read or dropped BEFORE the
    # listing a row holds now went up belongs to the old one: not the price now, not a drop of this listing
    up_since: dict[tuple, str | None] = {}
    for row in db.query("SELECT item_id, marketplace, status, url, price_live, price_read_at, posted_at FROM listings"):
        if row["item_id"] in items:
            items[row["item_id"]]["listings"][row["marketplace"]] = {"status": row["status"], "url": row["url"]}
            up_since[(row["item_id"], row["marketplace"])] = row["posted_at"]
            if row["status"] == "posted" and row["price_live"] is not None \
                    and not _earlier(row["price_read_at"], row["posted_at"]):   # WO41: the price on the site now
                drops = items[row["item_id"]]["drops"]
                drops["price_now"] = min(drops.get("price_now") or row["price_live"], row["price_live"])
    for row in db.query("SELECT item_id, marketplace, old_price, new_price, done_at FROM price_changes "
                        "WHERE status = 'done' ORDER BY done_at"):
        if row["item_id"] in items and not _earlier(row["done_at"], up_since.get((row["item_id"], row["marketplace"]))):
            items[row["item_id"]]["drops"]["done"].append(
                {k: row[k] for k in ("marketplace", "old_price", "new_price", "done_at")})
    rank = {"cancelled": 0, "double_sale": 1}
    chosen: dict[str, tuple] = {}
    for row in db.query("SELECT s.item_id, s.marketplace, s.sold_at, s.price, s.ship_by, s.shipped_at, s.delivered_at, "
                        "s.status, o.status AS site_status FROM sales s LEFT JOIN orders o ON o.sale_id = s.id "
                        "WHERE s.item_id IS NOT NULL AND s.status <> 'merged'"):
        key = (rank.get(row["status"], 2), row["sold_at"] or "")
        if row["item_id"] in items and (row["item_id"] not in chosen or key > chosen[row["item_id"]][0]):
            chosen[row["item_id"]] = (key, row)
    for item_id, (_, row) in chosen.items():
        items[item_id]["sale"] = {**{k: row[k] for k in ("marketplace", "sold_at", "price", "ship_by", "shipped_at",
                                                          "status")},
                                  "shipping": shipping(row["status"], row["shipped_at"], row["delivered_at"],
                                                       row["site_status"])}
    for row in db.query("SELECT s.id, s.title_seen, s.marketplace, s.sold_at, s.price, s.ship_by, s.shipped_at, "
                        "s.delivered_at, s.status, o.status AS site_status FROM sales s "
                        "LEFT JOIN orders o ON o.sale_id = s.id WHERE s.item_id IS NULL AND s.status <> 'merged' "
                        "ORDER BY s.sold_at, s.id"):
        items[f"sale:{row['id']}"] = {
            "id": f"sale:{row['id']}", "title": row["title_seen"], "price": row["price"], "created_at": row["sold_at"],
            "listings": {}, "sale": {**{k: row[k] for k in ("marketplace", "sold_at", "price", "ship_by", "shipped_at",
                                                             "status")},
                                     "shipping": shipping(row["status"], row["shipped_at"], row["delivered_at"],
                                                          row["site_status"])}}
    unmatched = int(db.one("SELECT COUNT(*) AS n FROM sales WHERE status = 'unmatched'")["n"])
    swept = {row["source"].split(":", 1)[1]: row["last_seen"]
             for row in db.query("SELECT source, last_seen FROM heartbeats WHERE source LIKE 'orders:%'")}
    late = late_takedowns(db, now)
    for entry in late:                                  # WO40: still listed elsewhere 2 h after the sale
        if entry["item_id"] in items:
            items[entry["item_id"]]["still_listed"] = [site_name(m) for m in entry["sites"]]
    from . import ebay, watch                           # WO45 §3: the day's shares (the ledger)
    return {"items": list(items.values()), "unmatched": unmatched, "swept": swept, "generated_at": iso(now),
            "late_takedowns": [{**e, "line": late_line(e)} for e in late], "shares": watch.shares_today(db, now),
            **({"ebay": True} if ebay.on(db) else {})}       # WO57: the fourth column, only while eBay is on


def _earlier(a: object, b: object) -> bool:
    """Both are times and `a` is before `b` (either unknown: can't tell, so no)."""
    first, second = parse_time(a), parse_time(b)
    return first is not None and second is not None and first < second


def _drops(row: dict, now: datetime) -> dict:
    """WO41: an item's price drops for the dashboard — live on all its sites since, days live, the stage, the next
    drop (none once it is made — WO71: one cut a cycle; WO41 made two — or with the owner's 'no drop'); the drops made
    are added from price_changes."""
    since = parse_time(row.get("all_live_at"))
    nxt = parse_time(row.get("next_drop_at")) if not row.get("no_drop") else None
    return {"live_since": iso(since) if since else None, "days_live": (now - since).days if since else None,
            "stage": int(row.get("drop_stage") or 0), "next_drop_at": iso(nxt) if nxt else None,
            "no_drop": bool(row.get("no_drop")), "done": [], "price_now": None}


SHIPPING = ("to_ship", "shipped", "delivered", "completed")


def shipping(status: str | None, shipped_at: str | None, delivered_at: str | None, site_status: str | None) -> str:
    """Where a sale is (WO38): to_ship | shipped | delivered | completed | cancelled | returned — the furthest of our
    records (her own "shipped" reply included) and what its site last showed."""
    if status == "cancelled" or site_status == "cancelled":
        return "cancelled"
    if site_status == "returned":
        return "returned"
    ours = "delivered" if delivered_at else "shipped" if shipped_at else "to_ship"
    if site_status == "awaiting_scan" and ours == "to_ship":
        return "awaiting_scan"                          # WO66: label printed, no carrier scan yet
    if site_status in SHIPPING:
        return max(ours, site_status, key=SHIPPING.index)
    return ours


def test_message(chat: str = "ops", now: datetime | None = None, mode: str | None = None,
                 text: str | None = None) -> dict:
    """"✓ thrift-api is up — <local time>" to the ops chat (or the group), as the mode routes it; off sends nothing.
    WO45: `text`, when given, goes as it is instead — provision.py tells the owner the Shortcut's upload key this way,
    the one place it is shown (never logged here: the text is only ever handed to Telegram)."""
    now, mode = _clock(now), mode or util.mode()
    if chat not in telegram.CHAT_ENV:
        raise BadRequest("chat is ops or group")
    if text is not None and (not isinstance(text, str) or not text.strip()):
        raise BadRequest("text is a non-empty string")
    if mode == "off":
        return {"sent": False, "chat": chat, "mode": mode}
    sent = telegram.send(text.strip() if text else f"✓ thrift-api is up — {local_text(now)}", chat, now=now, mode=mode)
    return {"sent": sent, "chat": "ops" if mode == "replay" else chat, "mode": mode}


# --- small helpers -------------------------------------------------------------------------------------------------

def local_text(moment: datetime) -> str:
    """"Thu Oct 8, 11:05 AM EDT" in the owner's zone."""
    when = deadlines.local(moment)
    return (f"{deadlines.fmt_day(when.date())}, {when.hour % 12 or 12}:{when.minute:02d} "
            f"{'AM' if when.hour < 12 else 'PM'} {when.tzname()}")


def _title(db: Database, item_id: str | None, seen: str | None, listing_id: str | None = None) -> str:
    """The item's title, else the one the email gave, else the listing's id."""
    if item_id:
        row = db.one("SELECT title FROM items WHERE id = ?", (item_id,))
        if row and row["title"]:
            return row["title"]
    if seen:
        return seen
    return f"listing {listing_id}" if listing_id else "an item"


def day_of(value: object) -> date:
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def _clock(now: datetime | None) -> datetime:
    return util.aware(now) if now is not None else util.utcnow()


def _text(value: object) -> str:
    return "" if value is None else value if isinstance(value, str) else str(value)


def _dumps(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=_plain)


def _plain(value: object) -> str:
    if isinstance(value, datetime):
        return iso(value)
    if isinstance(value, date):
        return value.isoformat()
    raise TypeError(f"not JSON: {type(value).__name__}")


def _loads(text: str | None) -> dict | None:
    try:
        value = json.loads(text) if text else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
