"""WO74 §8 3 (the owner, 2026-12-11): Poshmark's cancellation meter — her Poshmark orders of the last 90 days and how
many were cancelled, on the 9 PM "📊 Today:" line every day and on every Poshmark cancellation's line.

Why: Poshmark restricted her account on Mon Dec 7 for one unshipped order, under the rule it set when it reinstated
her on Sep 22 ("any future unshipped or cancelled orders will result in a 3-day restriction … no additional warnings").
Her rate was 4 of 32 (12.5%) that day; the reported line is 3%. "Red at 2% or more."

Counted from thrift-api's own records, conservatively (who cancelled isn't readable, so every cancellation counts):
- an order: a Poshmark sale (hers included; never a `merged` duplicate) or an order the Mac's sweep read that no sale
  holds — counted by the day it SOLD;
- a cancellation: a cancelled sale or swept order — counted by the day it was CANCELLED: `sales.cancelled_at` (from
  WO74 on), else the sweep's first sight of it cancelled (`orders.seen_json`), else the sale's own read of its status
  (`status_read_at`), else its sale day. A first sight is never earlier than the cancellation itself, so an unknown day
  only ever keeps a cancellation in the window longer, never shorter.

`until`: the first day the rate is back to 3% or under, or no cancellation is left in the window, if no new order and
no new cancellation came — the day the last one ages out."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from . import deadlines
from .db import Database
from .util import parse_time

WINDOW = timedelta(days=90)
OVER = 0.03                  # Poshmark's reported line
RED_AT = 0.02                # the owner: red at 2% or more
HORIZON = 400                # days looked ahead for `until`


def _seen_cancelled(seen_json: str | None) -> datetime | None:
    try:
        seen = json.loads(seen_json) if seen_json else {}
    except ValueError:
        return None
    return parse_time(seen.get("cancelled")) if isinstance(seen, dict) else None


def events(db: Database) -> tuple[dict[str, datetime], dict[str, datetime]]:
    """({order key: sold at}, {order key: cancelled at}) of every Poshmark order we hold. A sale and the swept order it
    holds are one order (the sale's key)."""
    sold: dict[str, datetime] = {}
    cancelled: dict[str, datetime] = {}
    keys: dict[str, str] = {}
    swept = {row["order_id"]: row for row in db.query(
        "SELECT order_id, sale_id, sold_at, status, seen_json, last_seen FROM orders WHERE marketplace = 'poshmark'")}
    by_sale = {row["sale_id"]: row for row in swept.values() if row["sale_id"]}
    for s in db.query("SELECT id, order_id, sold_at, status, cancelled_at, status_seen, status_read_at FROM sales "
                      "WHERE marketplace = 'poshmark' AND status <> 'merged'"):
        key = s["order_id"] or s["id"]
        keys[s["id"]] = key
        at = parse_time(s["sold_at"])
        if at is not None:
            sold[key] = min(at, sold.get(key, at))
        if s["status"] == "cancelled":
            order = by_sale.get(s["id"]) or swept.get(s["order_id"] or "")
            when = (parse_time(s["cancelled_at"]) or (_seen_cancelled(order["seen_json"]) if order else None)
                    or (parse_time(s["status_read_at"]) if s["status_seen"] == "cancelled" else None) or at)
            if when is not None:
                cancelled[key] = min(when, cancelled.get(key, when))
    for o in swept.values():
        key = keys.get(o["sale_id"] or "") or o["order_id"]
        at = parse_time(o["sold_at"])
        if at is not None and key not in sold:
            sold[key] = at
        if o["status"] == "cancelled" and key not in cancelled:
            when = _seen_cancelled(o["seen_json"]) or parse_time(o["last_seen"])
            if when is not None:
                cancelled[key] = when
    return sold, cancelled


def _count(sold: dict, cancelled: dict, end: datetime) -> tuple[int, int]:
    start = end - WINDOW
    return (sum(1 for at in sold.values() if start < at <= end),
            sum(1 for at in cancelled.values() if start < at <= end))


def _rate(orders: int, cancels: int) -> float:
    return cancels / orders if orders else (1.0 if cancels else 0.0)


def poshmark(db: Database, now: datetime) -> dict:
    """{"orders", "cancelled", "rate", "until": date | None} for the 90 days up to `now`."""
    sold, cancelled = events(db)
    orders, cancels = _count(sold, cancelled, now)
    rate = _rate(orders, cancels)
    until: date | None = None
    if rate > OVER:
        # the counts change only when an order or a cancellation leaves the window: the first such moment after which
        # the rate is back to OVER or under (or no cancellation is left) — the same day whenever it is asked
        moments = sorted(at + WINDOW for at in (*sold.values(), *cancelled.values()) if at + WINDOW >= now)
        for moment in moments:
            if moment - now > timedelta(days=HORIZON):
                break
            o, c = _count(sold, cancelled, moment)
            if c == 0 or _rate(o, c) <= OVER:
                until = deadlines.local(moment).date()
                break
    return {"orders": orders, "cancelled": cancels, "rate": rate, "until": until}


def _pct(rate: float) -> str:
    return f"{rate * 100:.1f}".rstrip("0").rstrip(".")


def line(meter: dict) -> str:
    """"🔴 Poshmark cancellations, last 90 days: 4 of 32 orders (12.5%) — over 3% until ~Sun Mar 7"."""
    dot = "🔴" if meter["rate"] >= RED_AT else "🟢"
    n = meter["orders"]
    text = (f"{dot} Poshmark cancellations, last 90 days: {meter['cancelled']} of {n} order{'s' if n != 1 else ''} "
            f"({_pct(meter['rate'])}%)")
    if meter["rate"] > OVER and meter["until"]:
        text += f" — over 3% until ~{deadlines.fmt_day(meter['until'])}"
    return text
