"""WO72 — every open sale's shipping status, read from its site TWO ways (the owner, 2026-11-29: "agent needs to see each
platform sold orders and open chats to see if it was shipped").

Live 2026-11-22 → 29: Vinted's sold-orders JSON answered 404 and no Vinted sale was seen shipped, delivered or
cancelled for a week; the job watch said so once. One source a site isn't enough. The first way is the site's sold
orders (orders.py, the sweep, as since WO38). This is the second: **the sale's own page**, read whenever the first way
didn't settle it —

- **Vinted**: the sale's transaction (`/api/v2/transactions/<id>`, the id its sale email named): its status words and
  their dates. Not a conversation: no chat is opened. A sale without that id: its conversation in the inbox — opened
  (its JSON, for the transaction it names) only when it has NO unread message; an unread one is never opened, and when
  nothing else can tell the status, ONE private "💬 … the buyer has an unread message — open the chat in the app; I
  didn't, to keep it unread." The inbox LIST (its unread flags) is read before and after each transaction read of a
  sale whose chat is unread: still unread after = the proof the read marked nothing (`unread_kept`); one that marked
  it would stop those reads at once (kv `vinted_tx_marks_read`, ONE private line).
- **Depop**: the sale's receipt — its sold-item page's own data (`/presentation/api/v1/receipts/<purchase id>/`); a
  sale without a purchase id (found sold by the photo check): the receipts sold near it, each one's own receipt read
  until one carries our SKU or the listing's slug.
- **Poshmark**: the order page `/order/sales/<id>` (its unit's status and times).
- **eBay**: thrift-api's own (the order by API).

**When** (`due`): after each sweep of the site (worked or not — kv `sale_reads_asked`), at 8:30 PM and 8:50 PM (before
the 9 PM list), and every 2 hours from 2:00 PM for a sale whose ship-by is today or tomorrow; `thrift orders
--read-sales` asks for every open sale at the next idle turn. **Which** (`reasons`): an open sale (thrift-api's
`GET /sales?state=unsettled`) whose site's orders read failed, that isn't in it, whose status is still "to ship" 24
hours after the sale, or whose ship-by is today or tomorrow — never once it is past (`soon`). **How often** (WO74 2d,
the owner 2026-12-11 — live Nov 29 → Dec 7 one overdue Poshmark order's page was read 56 times, each run of every
kind reading it again, "its ship-by is today or tomorrow" firing a week after its ship-by): ONE read of a sale every
6 hours at most, whatever the run (`GAP`, `free`); a read that failed once more 10 minutes later, then the 6 hours
too. **How**: one sale at a time, paced, on the site worker's
idle turns (never in the quiet hours, with PAUSE, the lid closed or a sign-in page); nothing typed, pressed, sent,
accepted, declined or marked; only status words and their dates leave the page (no buyer, message, address or
tracking number). The reads go to thrift-api as `POST /orders {"per_sale": true}` entries tied to the sale
(`sale_id`), with `via` (transaction | chat | order page) and `read_at`."""
from __future__ import annotations

import asyncio
import json
import time
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from thrift_agent import notify
from thrift_agent.db import DB, loads

SITES = ("poshmark", "depop", "vinted")
LABEL = {"poshmark": "Poshmark", "depop": "Depop", "vinted": "Vinted", "ebay": "eBay"}
TZ = "America/New_York"
AFTER = timedelta(hours=24)             # still "to ship" this long after the sale → its own page
SOON_FROM = 14                          # a ship-by today / tomorrow: from 2:00 PM …
SOON_EVERY = timedelta(hours=2)         # … every 2 hours
EVENING = ((20, 30), (20, 50))          # every open sale checked before the 9 PM list
GAP = timedelta(hours=6)                # WO74 2d: one read of a sale every 6 hours at most, whatever the run's kind
#                                         (a sweep's, the evening's, a ship-by soon, her ask) — before, only a sweep's
#                                         run waited (2 h) and the others read it again each time
PER_TURN = 2                            # sales read on one idle turn …
PACE = 4.0                              # … this many seconds apart
RETRY_FAILED = timedelta(minutes=10)    # a read that failed (the extension busy, a page that didn't load) …
TRIES = 2                               # … tried again this long after, while its failures in a row are fewer (then GAP)
CACHE_FOR = 120.0                       # GET /sales?state=unsettled kept this long (seconds)
OPEN_STATES = ("to_ship", "awaiting_scan")
FINAL = ("shipped", "delivered", "completed", "cancelled", "returned")
VIAS = ("orders", "transaction", "chat", "order page", "api")

KV_ASKED = "sale_reads_asked"           # {site: iso} — a sweep (worked or not) asked for this site's per-sale reads
KV_RUN = "sale_reads_run"               # {site: {"started", "kind", "done_at", "evening", "soon_at", "asked_at"}}
KV_READ = "sale_reads_last"             # {sale_id: {"at", "site", "status", "via", "why", "unread", "title", …}}
KV_UNREAD = "sale_unread_said"          # {sale_id: iso} — the 💬 line said (once per unread episode)
KV_NOW = "sale_reads_now"               # {site: iso} — `thrift orders --read-sales`: every open sale, next idle turn
KV_MARKS = "vinted_tx_marks_read"       # iso: a transaction read marked a buyer's message read — those reads stop

_cache: dict = {"at": 0.0, "rows": None}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="seconds")


def _when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return t.replace(tzinfo=timezone.utc) if t is not None and t.tzinfo is None else t


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _kv(db: DB, key: str) -> dict:
    data = loads(db.kv_get(key))
    return data if isinstance(data, dict) else {}


def _put(db: DB, key: str, field: str, value) -> None:
    with db.tx():
        data = _kv(db, key)
        if value is None:
            data.pop(field, None)
        else:
            data[field] = value
        db.kv_set(key, json.dumps(data, sort_keys=True))


# ---------------------------------------------------------------- the open sales (thrift-api's)

def open_sales(db: DB, site: str | None = None, fresh: bool = False) -> list[dict] | None:
    """thrift-api's open sales (GET /sales?state=unsettled; an API from before WO72: state=open), of one site or all;
    kept CACHE_FOR seconds. None when the API can't be asked (nothing is read then: a sale we can't name is no read)."""
    from thrift_agent import sales
    if fresh or _cache["rows"] is None or time.monotonic() - _cache["at"] > CACHE_FOR:
        client = sales.api()
        if client is None:
            return None
        try:
            try:
                data = client.get("/sales", {"state": "unsettled"})
            except sales.ApiError as e:
                if not e.refused:
                    raise
                data = client.get("/sales", {"state": "open"})            # thrift-api from before WO72
        except sales.ApiError as e:
            db.log(None, "sale_reads_no_list", {"error": str(e)[:200]})
            return None
        rows = data.get("sales", []) if isinstance(data, dict) else data
        _cache.update(at=time.monotonic(), rows=[r for r in rows or [] if isinstance(r, dict)])
    rows = [r for r in _cache["rows"] if not is_settled(r)]
    return [r for r in rows if r.get("marketplace") == site] if site else rows


def forget_cache() -> None:
    _cache.update(at=0.0, rows=None)


def is_settled(sale: dict) -> bool:
    """A sale shipped, delivered, completed, cancelled or returned by what we know of it — nothing more to read."""
    if sale.get("status") in ("cancelled", "done", "merged", "double_sale"):
        return True
    if sale.get("shipped_at") or sale.get("delivered_at"):
        return True
    return (sale.get("status_seen") or sale.get("order_status")) in FINAL


# ---------------------------------------------------------------- which, and when

def reasons(sale: dict, state: dict, now: datetime | None = None, tz: str = TZ) -> list[str]:
    """Why this open sale's own page is to be read now (none: the site's orders read settled it). `state`: the site's
    orders read (orders.read_state)."""
    now = now or _now()
    out = []
    if state.get("fails"):
        out.append("its orders read failed")
    elif state.get("ok_at") is None:
        out.append("its orders were never read")
    else:
        oid, seen = str(sale.get("order_id") or ""), state.get("seen") or {}
        if not ((oid and oid in seen) or sale.get("id") in (state.get("seen_sales") or ())):
            out.append("not in its orders read")
    status = sale.get("order_status") or sale.get("status_seen")
    sold = _when(sale.get("sold_at"))
    if (status is None or status in OPEN_STATES) and sold is not None and now - sold >= AFTER:
        if not _own_page_seen(sale, state):
            out.append("still to ship 24 h after the sale")
    if soon(sale, now, tz):
        out.append("its ship-by is today or tomorrow")
    return out


def _own_page_seen(sale: dict, state: dict) -> bool:
    """Poshmark's sweep reads the open orders' own pages itself (orders.read_poshmark, DETAILS): an order its last sweep
    read that way needs no second read for being still to ship."""
    seen = state.get("seen") or {}
    return seen.get(str(sale.get("order_id") or "")) == "order page"


def soon(sale: dict, now: datetime | None = None, tz: str = TZ) -> bool:
    """The ship-by day is today or tomorrow in New York — never once it has passed (WO74 2d: "past" was soon too, and an
    overdue Poshmark order was read on every run for a week)."""
    by = _day(sale.get("ship_by"))
    today = (now or _now()).astimezone(ZoneInfo(tz)).date()
    return by is not None and today <= by <= today + timedelta(days=1)


def free(read: dict, now: datetime | None = None) -> bool:
    """WO74 2d: may this sale's own page be read now? Never read, or its last read GAP (6 h) ago — whatever the run
    asking. A read that failed is tried once more RETRY_FAILED later while its failures in a row are fewer than TRIES;
    after that it waits GAP too. A last read stamped in the future (a clock set back) blocks nothing."""
    now = now or _now()
    at = _when(read.get("at"))
    if at is None or at > now:
        return True
    if read.get("error") and int(read.get("tries") or 0) < TRIES:
        return now - at >= RETRY_FAILED
    return now - at >= GAP


def ask(db: DB, site: str, now: datetime | None = None) -> None:
    """A sweep of `site` ran (worked or failed): its per-sale reads are due."""
    if site in SITES:
        _put(db, KV_ASKED, site, _iso(now or _now()))


def request_all(db: DB, sites: list[str] | None = None, now: datetime | None = None) -> list[str]:
    """`thrift orders --read-sales`: every open sale of these sites read at the site worker's next idle turn."""
    sites = [x for x in (sites or SITES) if x in SITES]
    for site in sites:
        _put(db, KV_NOW, site, _iso(now or _now()))
    db.log(None, "sale_reads_requested", {"sites": sites})
    return sites


def due(db: DB, site: str, now: datetime | None = None, tz: str = TZ) -> str | None:
    """The kind of per-sale run due for `site` now, or None: "now" (her ask), "evening" (8:30 / 8:50 PM), "sweep" (a
    sweep ran since the last run), "soon" (every 2 h from 2:00 PM: the ship-by today / tomorrow ones)."""
    now = now or _now()
    run = _kv(db, KV_RUN).get(site) or {}
    if _kv(db, KV_NOW).get(site):
        return "now"
    local = now.astimezone(ZoneInfo(tz))
    for hh, mm in EVENING:
        mark = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if local >= mark and (run.get("evening") or "") < mark.strftime("%Y-%m-%d %H:%M"):
            return "evening"
    asked = _when(_kv(db, KV_ASKED).get(site))
    if asked is not None and asked > (_when(run.get("asked_at")) or datetime.min.replace(tzinfo=timezone.utc)):
        return "sweep"
    soon_at = _when(run.get("soon_at"))
    if local.hour >= SOON_FROM and (soon_at is None or now - soon_at >= SOON_EVERY
                                    or soon_at.astimezone(ZoneInfo(tz)).date() != local.date()):
        return "soon"
    return None


def wanted(db: DB, site: str, kind: str, sales_: list[dict], state: dict, started: datetime,
           now: datetime | None = None) -> list[tuple[dict, list[str]]]:
    """The sales this run reads, with why, soonest ship-by first. WO74 2d: a sale read in the last GAP (6 h) isn't
    read again by any run — a sweep's, the evening's, a ship-by soon or her ask (`free`); a read since the run started
    is one of them."""
    now = now or _now()
    last = _kv(db, KV_READ)
    out = []
    for sale in sales_:
        if is_settled(sale):
            continue
        if not free(last.get(sale.get("id")) or {}, now):
            continue                                           # read in the last 6 h (a failed one: 10 min, twice)
        why = reasons(sale, state, now)
        if kind == "now":
            why = why or ["asked for every open sale"]
        elif kind == "soon":
            why = [w for w in why if "ship-by" in w]
        if why:
            out.append((sale, why))
    out.sort(key=lambda p: (str(p[0].get("ship_by") or "9999"), str(p[0].get("sold_at") or "")))
    return out


def retrying(db: DB, site: str, started: str | None, open_ids: set) -> bool:
    """A sale of this run whose read failed and has a try left (it waits RETRY_FAILED): the run isn't over."""
    return any(r.get("site") == site and r.get("error") and r.get("run") == started and int(r.get("tries") or 0) < TRIES
               and sid in open_ids for sid, r in _kv(db, KV_READ).items())


# ---------------------------------------------------------------- one turn

async def turn(s, db: DB, site: str, read, now: datetime | None = None, per_turn: int = PER_TURN,
               pace: float = PACE) -> list[dict]:
    """The site's per-sale reads on one idle turn: a run started when one is due, then up to `per_turn` of its sales
    read one at a time (`read(sale)` → the reader's answer, see orders.read_*_sale), each sent to thrift-api at once.
    Returns what was read this turn."""
    from thrift_agent import orders
    now = now or _now()
    runs = _kv(db, KV_RUN)
    run = runs.get(site) or {}
    if not run.get("started"):
        kind = due(db, site, now)
        if kind is None:
            return []
        run = {**run, "started": _iso(now), "kind": kind}
        if kind == "now":
            _put(db, KV_NOW, site, None)
        if kind == "evening":
            local = now.astimezone(ZoneInfo(TZ))
            marks = [local.replace(hour=hh, minute=mm, second=0, microsecond=0) for hh, mm in EVENING]
            run["evening"] = max(m for m in marks if local >= m).strftime("%Y-%m-%d %H:%M")
        if kind == "sweep":
            run["asked_at"] = _kv(db, KV_ASKED).get(site)
        if kind == "soon":
            run["soon_at"] = _iso(now)
        _put(db, KV_RUN, site, run)
        db.log(None, "sale_reads_started", {"site": site, "kind": kind})
    sales_ = open_sales(db, site)
    if sales_ is None:
        return []                                              # the API away: the run waits for it
    todo = wanted(db, site, run["kind"], sales_, orders.read_state(db, site), _when(run["started"]), now)
    if not todo:
        if retrying(db, site, run["started"], {x.get("id") for x in sales_}):
            return []                                          # a failed read has a try left: the run stays open
        _put(db, KV_RUN, site, {**run, "started": None, "done_at": _iso(now)})
        db.log(None, "sale_reads_done", {"site": site, "kind": run["kind"]})
        return []
    done = []
    for i, (sale, why) in enumerate(todo[:per_turn]):
        if i:
            await asyncio.sleep(pace)
        done.append(await read_one(s, db, site, sale, why, read, run=run["started"], now=now))
    return done


async def read_one(s, db: DB, site: str, sale: dict, why: list[str], read, run: str | None = None,
                   now: datetime | None = None) -> dict:
    """ONE sale's own page read, recorded and sent (see the module). Never raises for the site's answer: a failure is
    recorded as this sale's read ("error": tried again RETRY_FAILED later while its failures in a row are fewer than
    TRIES, then GAP), the run goes on. A reader's `found: False` without an error is an answer (nothing of this sale
    on that page), not a failure."""
    from thrift_agent import orders, sales
    t0 = time.monotonic()
    before = _kv(db, KV_READ).get(sale["id"]) or {}
    try:
        got = await read(sale) or {}
    except orders.Stopped:
        raise                                                   # a sign-in page: the worker's own rules
    except Exception as e:  # noqa: BLE001 — one sale's read failing is that sale's: the next one is read
        got = {"error": f"{type(e).__name__}: {e}"[:300]}
    status = got.get("status") or orders.status_of(site, got.get("status_text"))
    # the failures in a row, whatever run made them (WO74 2d: a new run no longer starts them over — after TRIES the
    # sale waits GAP like any read)
    tries = int(before.get("tries") or 0) + 1 if got.get("error") else 0
    record = {"at": _iso(now or _now()), "site": site, "status": status, "via": got.get("via"), "why": why,
              "unread": got.get("unread"), "title": sale.get("title") or sale.get("title_seen"),
              "sold_at": sale.get("sold_at"), "ship_by": sale.get("ship_by"), "error": got.get("error"),
              "status_text": got.get("status_text"), "found": got.get("found", True), "note": got.get("note"),
              "run": run, "tries": tries}
    _put(db, KV_READ, sale["id"], record)
    db.log(None, "sale_read", {"sale": sale["id"], "site": site, "why": why, "via": got.get("via"), "status": status,
                               "status_text": (got.get("status_text") or "")[:120] or None, "unread": got.get("unread"),
                               "unread_kept": got.get("unread_kept"), "found": got.get("found", True),
                               "error": got.get("error"), "ms": int((time.monotonic() - t0) * 1000),
                               "note": (got.get("note") or "")[:200] or None})
    if got.get("unread") and got.get("unread_kept") is False:
        _marks_read(db, sale)
    if got.get("unread") and status is None:
        say_unread(db, sale, site, maybe=bool(got.get("maybe")))
    elif not got.get("unread"):
        _put(db, KV_UNREAD, sale["id"], None)                  # read again later: a new unread message, a new line
    if status is None:
        if got.get("status_text") and not got.get("error"):
            orders.unknown_status(db, site, got["status_text"])
        return record
    entry = {"sale_id": sale["id"], "order_id": got.get("order_id") or sale.get("order_id"), "status": status,
             "status_text": (got.get("status_text") or "")[:120] or None, "via": got.get("via") or "order page",
             "read_at": record["at"], "title": sale.get("title") or sale.get("title_seen"),
             "sold_at": sale.get("sold_at")}
    for key in ("shipped_at", "delivered_at", "completed_at", "label_at"):
        if got.get(key):
            entry[key] = got[key]
    sent = sales.call(db, "/orders", {"marketplace": site, "swept_at": record["at"], "per_sale": True,
                                      "orders": [entry]})
    record["sent"] = sent
    _put(db, KV_READ, sale["id"], record)
    if status in FINAL:
        forget_cache()                                         # off the open list at the API: asked again fresh
    return record


def say_unread(db: DB, sale: dict, site: str, maybe: bool = False) -> None:
    """ONE private line for a sale whose status only its chat could tell, the chat holding a message of the buyer's she
    hasn't read: never opened by us (it would show as read to her). `maybe`: the sale's chat couldn't be told from the
    others without opening one — an unread chat came after the sale."""
    if _kv(db, KV_UNREAD).get(sale["id"]):
        return
    _put(db, KV_UNREAD, sale["id"], _iso(_now()))
    title = sale.get("title") or sale.get("title_seen") or "a sale"
    who = "the buyer may have an unread message" if maybe else "the buyer has an unread message"
    notify.say(f"💬 {title} ({LABEL.get(site, site)}): {who} — open the chat in the app; I didn't, to keep it unread.")


def marks_read(db: DB) -> bool:
    """A Vinted transaction read once marked a buyer's message read: no such read of a sale whose chat is unread."""
    return bool(db.kv_get(KV_MARKS))


def _marks_read(db: DB, sale: dict) -> None:
    if db.kv_get(KV_MARKS):
        return
    db.kv_set(KV_MARKS, _iso(_now()))
    db.log(sale.get("id"), "vinted_tx_marked_read", {"sale": sale.get("id")})
    notify.say(f"⚠️ Reading the Vinted transaction of {sale.get('title') or 'a sale'} marked the buyer's message read "
               "(it was unread before) — from now on a sale whose chat is unread isn't read at all; I'll say so instead.")


# ---------------------------------------------------------------- what the 9 PM list, the heartbeat and she see

def beat(db: DB) -> dict:
    """The heartbeat's `orders_reads` part (thrift-api's watchdog, WO72 §2): per site its orders read and its
    per-sale reads."""
    from thrift_agent import orders
    out = {}
    runs = _kv(db, KV_RUN)
    last = _kv(db, KV_READ)
    for site in SITES:
        st = orders.read_state(db, site)
        reads = [_when(r.get("at")) for r in last.values() if r.get("site") == site and r.get("status")]
        reads = [t for t in reads if t is not None]
        out[site] = {"ok_at": _iso(st["ok_at"]) if st["ok_at"] else None,
                     "failed_at": _iso(st["failed_at"]) if st["failed_at"] else None,
                     "fails": st["fails"], "since": _iso(st["since"]) if st["since"] else None,
                     "warned_on": st["warned_on"], "sale_reads_at": _iso(max(reads)) if reads else None,
                     "run": (runs.get(site) or {}).get("kind") if (runs.get(site) or {}).get("started") else None}
    return out


WAY = {"orders": "sold orders", "transaction": "the sale's own page", "order page": "the sale's own page",
       "chat": "its chat", "api": "eBay's API"}


def table(db: DB, now: datetime | None = None, tz: str = TZ) -> list[dict]:
    """Every open sale (thrift-api's) and every sale read in the last day: site, title, sold, ship-by, status, read by
    which way, when — what she is sent after a full run."""
    now = now or _now()
    rows, seen = [], set()
    last = _kv(db, KV_READ)
    for sale in open_sales(db, fresh=True) or []:
        seen.add(sale.get("id"))
        read = last.get(sale.get("id")) or {}
        mine = _when(read.get("at"))
        theirs = _when(sale.get("status_read_at"))
        newest_mine = mine is not None and (theirs is None or mine >= theirs) and read.get("status")
        rows.append({"site": sale.get("marketplace"), "title": sale.get("title") or sale.get("title_seen"),
                     "sold": sale.get("sold_at"), "ship_by": sale.get("ship_by"),
                     "status": (read.get("status") if newest_mine else None) or sale.get("status_seen")
                     or sale.get("order_status") or "not read",
                     "via": (read.get("via") if newest_mine else None) or sale.get("status_via"),
                     "at": (read.get("at") if newest_mine else None) or sale.get("status_read_at"),
                     "unread": read.get("unread"), "error": read.get("error") if not read.get("status") else None,
                     "note": read.get("note") if not read.get("status") else None})
    for sid, read in last.items():
        at = _when(read.get("at"))
        if sid in seen or at is None or now - at > timedelta(days=1) or not read.get("status"):
            continue
        rows.append({"site": read.get("site"), "title": read.get("title"), "sold": read.get("sold_at"),
                     "ship_by": read.get("ship_by"), "status": read.get("status"), "via": read.get("via"),
                     "at": read.get("at"), "unread": read.get("unread"), "error": None})
    rows.sort(key=lambda r: (str(r.get("ship_by") or "9999"), str(r.get("sold") or "")))
    return rows


def _clock(t) -> str:
    """"Sun Nov 29, 6:10 PM" (New York)."""
    moment = _when(t)
    if moment is None:
        return "—"
    local = moment.astimezone(ZoneInfo(TZ))
    return f"{local:%a} {local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M} {local:%p}"


def table_text(rows: list[dict]) -> str:
    """The table as ONE private message, two lines a sale: "1. Vinted · <title> · sold Nov 28 · ship by Dec 7" and
    "    shipped — read Sun Nov 29, 6:10 PM: Vinted, the sale's own page"."""
    if not rows:
        return "📦 Open sales: none — nothing waits to ship."
    out = [f"📦 Every open sale, its status read on its own site ({len(rows)}):"]
    for i, r in enumerate(rows, 1):
        site = LABEL.get(r.get("site"), str(r.get("site") or ""))
        title = str(r.get("title") or "")
        if len(title) > 52:
            title = title[:51].rsplit(" ", 1)[0].rstrip(" ,·-") + "…"
        head = f"{i}. {site} · {title}"
        if (sold := _day(r.get("sold"))) is not None:
            head += f" · sold {sold:%b} {sold.day}"
        if (by := _day(r.get("ship_by"))) is not None:
            head += f" · ship by {by:%b} {by.day}"
        status = str(r.get("status") or "not read").replace("_", " ")
        if r.get("at"):
            how = WAY.get(r.get("via") or "", r.get("via") or "")
            line = f"{status} — read {_clock(r.get('at'))}: {site}{', ' + how if how else ''}"
        else:
            line = f"not read — {r.get('error') or r.get('note') or 'nothing could read it yet'}"
        if r.get("unread"):
            line += " · 💬 an unread chat, not opened"
        out += [head, f"    {line}"]
    return "\n".join(out)
