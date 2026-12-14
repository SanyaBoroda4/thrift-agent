"""WO38 — the sites' sold orders, read only (none of the three sites emails the seller when an order ships, so the
reminders, the overdue line and the dashboard's "to ship" must follow what each site itself says).

Section 1, the diagnostic instrument (`probe`): each site's sold-orders page read in a tab of its own — Depop and
Vinted through the Thrift Chrome's extension (an "orders" job, in a separate "Orders" window), Poshmark as a second page
of its own browser (never the poster's page) — nothing clicked, and every JSON the page itself loaded read again
same-origin (GET only). Buyer data is never kept: `scrub` keeps a document's shape and only the values of fields that
cannot name a person (ids, status words, titles, prices, dates, the listing's address); a buyer, an address, a name,
a tracking number, a message are "<scrubbed>" — in the extension too (common.js T.scrub), before anything leaves the
page."""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from thrift_agent import power
from thrift_agent.config import Settings

SITES = ("poshmark", "depop", "vinted")
# (Poshmark's /news/order is never opened: its page marks the order notifications as seen when it opens — WO38 §1)
# WO72: Vinted's list asked for all its sold orders (live 2026-11-29 9:42 AM its default view drew 1: the one in progress)
URLS = {"poshmark": "https://poshmark.com/order/sales",
        "depop": "https://www.depop.com/sellinghub/sold-items/",
        "vinted": "https://www.vinted.com/my_orders?order_type=sold&status=all"}
SCRUBBED = "<scrubbed>"
# The same rules as the page's (ext/content/common.js T.scrub): a key is cut into its words (camelCase and snake_case
# alike); a value under a DENY word is "<scrubbed>" (its whole subtree), a string is kept only under a SAFE word.
DENY_WORDS = frozenset((
    "buyer buyers seller sellers user users username usernames login email emails mail phone address addresses street "
    "city zip zipcode postal postcode recipient recipients name names firstname lastname fullname nickname tracking "
    "carrier photo photos avatar avatars picture pictures image images thumb thumbnail thumbnails message messages "
    "body note notes comment comments feedback review reviews token tokens secret password signature lat lng latitude "
    "longitude location geo ip").split())
SAFE_WORDS = frozenset((
    "id ids uuid status state statuses title price amount currency total subtotal fee fees earning earnings payout "
    "date time at created updated paid sold shipped sent delivered completed cancelled canceled refunded returned type "
    "kind count size brand sku slug url path href code transaction order item items listing product variant quantity "
    "condition category val value step stage phase display text label").split())
FILE_WORDS = frozenset({"url", "pdf", "file", "link", "download"})
ORDER_VOCAB = frozenset((
    "a an the to be is was has have been on in out of for by at its it your you this that and or not yet no all new "
    "view details more order orders ordered sold sale sales item items paid payment received pending processing "
    "awaiting await waiting ship shipped shipping shipment sent send parcel package label labels printed print "
    "generated ready transit delivered delivery deliver arrived complete completed completion cancelled canceled "
    "cancel cancellation returned return returns refund refunded dispute disputed issue reported open opened closed "
    "status tracking track way dropped off picked up confirm confirmed accept accepted rate rated rating left day days "
    "hour hours minute minutes ago today tomorrow yesterday overdue late buyer seller mark marked as expected "
    "estimated date due jan feb mar apr may jun jul aug sep sept oct nov dec january february march april june july "
    "august september october november december mon tue wed thu fri sat sun am pm est edt "
    # WO72: the words of a sale's own status (Vinted's transaction titles, Depop's receipt states)
    "successful successfully dispatched carrier courier handed collected prepare preparing wait until within must now "
    "will please already money transferred balance wallet reserved finished done").split())


def words_of(key: str) -> list[str]:
    """"buyerUsername" → ["buyer", "username"]; "display_status" → ["display", "status"]."""
    return [w for w in re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(key)).lower()) if w]


def mask(text: str) -> str:
    """E-mail addresses, @handles and long numbers (a tracking number) out of a kept string."""
    text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.]+", "<email>", str(text))
    text = re.sub(r"@[\w.-]+", "@<user>", text)
    return re.sub(r"\d{15,}", "<long number>", text)


def scrub(obj: object, key: str = "", depth: int = 0, max_list: int = 8) -> object:
    """`obj` with its shape kept and nothing that could name a person: a value under a DENY word is "<scrubbed>" (an
    is_/has_/can_ flag and a *_count / *_at / *_date aside), a label's file too; a string is kept only under a SAFE
    word, masked, 120 characters at most — any other string is "<str>"; lists keep `max_list` elements."""
    words = words_of(key) if key else []
    flag = bool(words) and (words[0] in ("is", "has", "can") or words[-1] in ("count", "at", "date", "timestamp"))
    file_of_label = "label" in words and bool(FILE_WORDS & set(words))
    if file_of_label or (DENY_WORDS & set(words) and not flag):
        return obj if obj in (None, "") else SCRUBBED
    if depth > 12:
        return "<deep>"
    if isinstance(obj, dict):
        return {str(k): scrub(v, str(k), depth + 1, max_list) for k, v in obj.items()}
    if isinstance(obj, list):
        out = [scrub(v, key, depth + 1, max_list) for v in obj[:max_list]]
        return out + ([f"<{len(obj) - max_list} more>"] if len(obj) > max_list else [])
    if isinstance(obj, str):
        return mask(obj)[:120] if SAFE_WORDS & set(words) else "<str>"
    return obj


def status_texts(texts: list[str], limit: int = 40) -> list[str]:
    """The short texts that say where an order is ("Awaiting shipment", "Order complete"), each once — kept only when
    every word is an order word, a number, a price or a date: a person's name never passes."""
    out: list[str] = []
    for raw in texts:
        t = re.sub(r"\s+", " ", str(raw or "")).strip()
        if not t or len(t) > limit or t in out:
            continue
        words = [w for w in re.split(r"[\s,·•|()]+", t.lower()) if w]
        # a number is a price, a date, a count — 10 characters at most: a tracking number never passes
        numeric = [bool(re.fullmatch(r"[#$]?\d[\d,.:/-]{0,9}", w)) for w in words]
        if all(n or w.rstrip(".:!?") in ORDER_VOCAB for w, n in zip(words, numeric)) and not all(numeric):
            out.append(t)
    return out


# ---------------------------------------------------------------- Poshmark: a second page of its own browser

STATE_MARK = re.compile(r"__INITIAL_STATE__\s*=\s*")
FETCH_TEXT = "u => fetch(u, {credentials: 'include'}).then(r => r.text())"
ROWS_JS = """() => [...document.querySelectorAll("a[href^='/order/sales/']")].map((a) => {
  const row = a.closest('tr, li, [class*=order], [class*=card]') || a;
  return {href: a.getAttribute('href'), cells: [...row.querySelectorAll('td, span, div, p')]
    .filter((n) => !n.childElementCount).map((n) => n.textContent.trim()).filter(Boolean).slice(0, 40)};
})"""


def parse_state(html: str) -> dict:
    m = STATE_MARK.search(html or "")
    if not m:
        raise ValueError("no __INITIAL_STATE__ on page")
    obj, _ = json.JSONDecoder().raw_decode(html, m.end())
    return obj


async def probe_poshmark(ctx, max_orders: int = 8) -> dict:
    """Section 1 on Poshmark: a NEW page of the poster's browser (never its posting page) — the sold-orders list
    (/order/sales → /seller-hub/sales: its rows, their status texts, its own state, the JSON answers the page itself
    receives), then each of the first `max_orders` orders' own page as JSON (same-origin GET,
    `$_order_details.order`), every document scrubbed. Nothing is clicked. Closed after."""
    page = await ctx.new_page()
    out: dict = {"site": "poshmark", "read_at": _now(), "pages": {}, "captured": []}
    pending: list[asyncio.Future] = []

    async def grab(resp) -> None:
        """One JSON answer the page itself received (its own calls; nothing is asked again), scrubbed."""
        try:
            if resp.request.resource_type not in ("xhr", "fetch") or "json" not in (resp.headers.get("content-type") or ""):
                return
            out["captured"].append({"url": shape(resp.url), "http": resp.status, "json": scrub(await resp.json(),
                                                                                                max_list=4)})
        except Exception as e:  # noqa: BLE001 — a body that can't be read is only counted
            out["captured"].append({"url": shape(resp.url), "error": type(e).__name__})

    page.on("response", lambda resp: pending.append(asyncio.ensure_future(grab(resp))))
    try:
        for name, url in (("sales", URLS["poshmark"]),):
            resp = await page.goto(url)
            await page.wait_for_load_state("domcontentloaded")
            await page.wait_for_timeout(2500)
            html = await page.content()
            entry: dict = {"url": page.url, "http": resp.status if resp else None, "title": await page.title()}
            try:
                entry["state"] = scrub(parse_state(html))
            except ValueError as e:
                entry["state_error"] = str(e)
            if name == "sales":
                rows = await page.evaluate(ROWS_JS)
                entry["rows"] = [{"href": r["href"], "status_texts": status_texts(r["cells"])} for r in rows[:30]]
            entry["status_texts"] = status_texts(await page.evaluate(
                "() => [...document.querySelectorAll('body *')].filter((n) => !n.childElementCount)"
                ".map((n) => n.textContent)"))
            out["pages"][name] = entry
        hrefs = list(dict.fromkeys(r["href"] for r in out["pages"]["sales"].get("rows", [])
                                   if r.get("href") and "?" not in r["href"]))     # ?action=messageModal: the same order
        orders = []
        for href in hrefs[:max_orders]:
            try:
                state = parse_state(await page.evaluate(FETCH_TEXT, href))
                order = (state.get("$_order_details") or {}).get("order") or {}
                orders.append({"href": href, "order": scrub(order, max_list=2)})
            except Exception as e:  # noqa: BLE001 — a page that can't be read is said, never a reason to stop
                orders.append({"href": href, "error": f"{type(e).__name__}: {str(e)[:120]}"})
        out["orders"] = orders
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await page.close()
    return out


LINK_WORDS = frozenset({"sell", "shop", "sales", "offers", "bundles", "likes", "listing", "closet", "seller-hub",
                        "order", "account", "feed", "create-listing", "edit-listing"})


def link_shape(href: str) -> str:
    """A link as a page probe keeps it: its path's first three parts when they are plain site words (LINK_WORDS), any
    other part "*" — a closet's name, a buyer's, a listing's words never leave the page."""
    from urllib.parse import urlsplit
    parts = [x for x in urlsplit(href).path.split("/") if x]
    return "/" + "/".join((x if x.lower() in LINK_WORDS else "*") for x in parts[:3]) + ("/…" if len(parts) > 3 else "")


STATE_WORDS = frozenset({"status", "state", "type", "kind", "reason"})


def shapes_only(obj: object, key: str = "") -> object:
    """A scrubbed document reduced to its SHAPE for a page recording (WO71): keys, flags, numbers and list lengths
    stay; a string stays only when its key's last word says what state a thing is in (STATE_WORDS, 40 characters) —
    any other is "<str>": no title, no id, no handle (`scrub` keeps a "display_…" value: a display handle too)."""
    if isinstance(obj, dict):
        return {k: shapes_only(v, str(k)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [shapes_only(v, key) for v in obj]
    if isinstance(obj, str):
        words = words_of(key)
        if obj.startswith("<") and obj.endswith(">"):
            return obj
        return mask(obj)[:40] if words and words[-1] in STATE_WORDS else "<str>"
    return obj


async def probe_page(ctx, url: str, wait_ms: int = 3000) -> dict:
    """WO71: ONE page of Poshmark read in a NEW page of the poster's own browser (never its posting page), nothing
    clicked — as `probe_poshmark` reads the sold orders: the page's own state and the JSON answers the page itself
    receives, every document scrubbed (`scrub`: shapes, flags and counts; never a name or a person's words), and the
    shapes of its links (`link_shape`). Closed after. For recording where a site keeps what the 30-day relist must
    read before a delete (a buyer's bundle) — `thrift relist-cycle --record`."""
    page = await ctx.new_page()
    out: dict = {"site": "poshmark", "read_at": _now(), "captured": []}
    pending: list[asyncio.Future] = []

    async def grab(resp) -> None:
        try:
            if resp.request.resource_type not in ("xhr", "fetch") or "json" not in (resp.headers.get("content-type") or ""):
                return
            out["captured"].append({"url": shape(resp.url), "http": resp.status,
                                    "json": shapes_only(scrub(await resp.json(), max_list=3))})
        except Exception as e:  # noqa: BLE001 — a body that can't be read is only counted
            out["captured"].append({"url": shape(resp.url), "error": type(e).__name__})

    page.on("response", lambda resp: pending.append(asyncio.ensure_future(grab(resp))))
    try:
        resp = await page.goto(url)
        await page.wait_for_load_state("domcontentloaded")
        await page.wait_for_timeout(wait_ms)
        out.update(url=link_shape(page.url), http=resp.status if resp else None)
        try:
            from thrift_agent import poshread      # the page as the site sent it: the drawn one lost its state
            out["state"] = shapes_only(scrub(parse_state(await poshread.served(resp, page)), max_list=3))
        except ValueError as e:
            out["state_error"] = str(e)
        links: dict = {}
        for href in await page.evaluate("() => [...document.querySelectorAll('a[href]')].map((a) => a.href)"):
            links[link_shape(href)] = links.get(link_shape(href), 0) + 1
        out["links"] = dict(sorted(links.items())[:200])
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        await page.close()
    return out


def shape(url: str) -> str:
    """An address as the probe keeps it: host and path (long numbers masked), the query's keys only."""
    from urllib.parse import parse_qsl, urlsplit
    u = urlsplit(url)
    keys = "&".join(k for k, _ in parse_qsl(u.query, keep_blank_values=True))
    return f"{u.netloc}{re.sub(r'[0-9]{6,}', '<n>', u.path)}" + (f"?{keys}" if keys else "")


# ---------------------------------------------------------------- Depop, Vinted: the extension's "orders" job

# Probe 2: the site's own JSON of the sold orders, read once with GET (Depop's from its API host, the way its page does)
CANDIDATES = {"depop": ["https://webapi.depop.com/presentation/api/v1/receipts/?role=seller&limit=12"],
              "vinted": ["https://www.vinted.com/api/v2/my_orders?type=sold&status=all&page=1&per_page=20"]}


async def probe_extension(poster, url: str, timeout: float = 150, known: list[str] | None = None,
                          candidates: list[str] | None = None, read_own: bool = False) -> dict:
    """Section 1 on Depop / Vinted: the extension's "orders" job (ext/content/common.js T.orders) in the Thrift
    Chrome's "Orders" window — the page read, nothing clicked: the site's own JSON of the orders (CANDIDATES, scrubbed
    in the page), the order rows as drawn (links, status words), the status words and data-testids it shows. A row's
    title leaves the page only when it is one of `known` (our titles): anything else could be a person's name. {"error",
    "page"} when it couldn't."""
    job = {"orders_url": url, "probe": True, "known": known or [],
           "candidates": candidates if candidates is not None else CANDIDATES.get(poster.name, [])}
    if read_own:                                      # WO71's recording: no address named — the page's own same-site
        job.pop("candidates")                         # JSON calls are read again instead (scrubbed in the page)
    ev = await poster._job("orders", job, timeout)
    keep = ("url", "title", "resources", "documents", "status_texts", "testids", "links", "candidates", "rows",
            "message", "page", "stage", "event")
    out = {"site": poster.name, "read_at": _now(), **{k: ev.get(k) for k in keep if k in ev}}
    for row in out.get("rows") or []:                 # the page kept only ours; checked again here
        if not any(same_words(row.get("title") or "", t) for t in known or []):
            row["title"] = "<other>"
    return out


def same_words(a: str, b: str, share: float = 0.6) -> bool:
    """Two titles with most of their words in common (case and punctuation aside): a row shows ours, maybe cut."""
    wa, wb = set(re.findall(r"[a-z0-9]+", (a or "").lower())), set(re.findall(r"[a-z0-9]+", (b or "").lower()))
    return bool(wa and wb) and len(wa & wb) >= share * min(len(wa), len(wb)) and len(wa & wb) >= 2


# ---------------------------------------------------------------- the diagnostic run

async def probe(s: Settings, sites: list[str]) -> dict:
    """`thrift orders --probe`: each site's sold orders read (the poster stopped: its browser profile, the bridge's
    port), every result saved scrubbed to <control>/orders_probe/<site>.json. Returns {site: result}."""
    from thrift_agent.post import takedown
    known = known_titles(s)
    ps, bridge, pw, ctx = await takedown._open(s, sites)
    results = {}
    try:
        for mp in sites:
            try:
                if mp == "poshmark":
                    results[mp] = await probe_poshmark(ctx)
                else:
                    results[mp] = await probe_extension(ps[mp], URLS[mp], known=known)
            except Exception as e:  # noqa: BLE001 — one site's failure is said; the others go on
                results[mp] = {"site": mp, "error": f"{type(e).__name__}: {str(e)[:200]}"}
    finally:
        await takedown._close(bridge, pw, ctx)
    folder = s.path("control") / "orders_probe"
    folder.mkdir(parents=True, exist_ok=True)
    for mp, result in results.items():
        (folder / f"{mp}.json").write_text(json.dumps(result, indent=1, ensure_ascii=False), encoding="utf-8")
    return results


def known_titles(s: Settings) -> list[str]:
    """Our items' titles (each site's, from the item's renders) and the titles of the sales the API knows (ours or
    not): the only titles a probe keeps."""
    from thrift_agent import sales
    from thrift_agent.db import DB
    titles = []
    for row in DB(s.path("db")).conn.execute("SELECT renders FROM items WHERE renders IS NOT NULL"):
        try:
            renders = json.loads(row["renders"] or "{}") or {}
        except ValueError:
            continue
        titles += [r["title"] for r in renders.values() if isinstance(r, dict) and r.get("title")]
    client = sales.api()
    if client is not None:
        try:
            data = client.get("/sales", {"state": "all"})
            titles += [x.get("title") or "" for x in (data.get("sales", []) if isinstance(data, dict) else data)]
        except Exception:  # noqa: BLE001 — the API down: our own titles only
            pass
    return [t for t in titles if t]


def probe_line(r: dict) -> str:
    """One line per site for the terminal: what the probe read, or why not."""
    if r.get("error") or r.get("event") == "error":
        return f"✗ {r.get('page') or ''} {r.get('error') or r.get('message') or ''}".strip()
    if r.get("site") == "poshmark":
        sales = r.get("pages", {}).get("sales", {})
        return (f"{len(sales.get('rows') or [])} order rows, {len(r.get('orders') or [])} order pages read; "
                f"statuses: {', '.join(sales.get('status_texts') or [])[:160]}")
    jsons = [x["url"] for x in r.get("resources") or [] if x.get("json") is not None]
    own = [f"{c.get('url')} → {c.get('http') or c.get('error')}" for c in r.get("candidates") or []]
    return (f"{len(r.get('resources') or [])} requests ({len(jsons)} JSON read); {len(r.get('rows') or [])} order rows; "
            f"own JSON: {'; '.join(own) or 'none asked'}; statuses: {', '.join(r.get('status_texts') or [])[:160]}")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- §2, the sweep

EVERY = timedelta(hours=6)              # every 6 hours
FIRST_HOUR = 8                          # the day's first sweep: the first moment the Mac is awake from 8 AM
EVENING = (20, 30)                      # WO65: one more at 8:30 PM, so the 9 PM shipping list is at most ~30 min old
LAST_LOOK = (20, 50)                    # WO66: and at 8:50 PM for a site whose last sweep still had a parcel to ship or
                                        # waiting for its scan — a USPS scan between 8:30 and 9 still counts
RETRY = timedelta(minutes=30)           # a sweep that failed is tried again after this
# WO74 7e (live Mon 2026-11-09 8:03–9:47 AM: Poshmark's order list loaded every 20 s, 154 times — Poshmark paused for
# item failures, the sweep stepped aside for a waiting listing the paused worker never started, and a sweep that
# stepped aside recorded nothing, so it was due again at the next idle turn): two sweeps of one site never START
# closer than this, whatever asks — a sweep that read, failed, stepped aside or met a sign-in page alike (kv
# KV_TRIED). 20 minutes: the schedule's own shortest gap (8:30 PM → the 8:50 PM last look, WO66).
FLOOR = timedelta(minutes=20)
BUDGET = 60.0                           # inside the pause after a listing only when this much of it is left
RECENT = timedelta(days=60)             # older orders are not sent
DETAILS = 10                            # Poshmark: the open orders' own pages read, at most (WO66: 4 → 10 — the to-ship
                                        # ones AND the ones Poshmark calls "Shipped": scanned, or only her label?)
KV_SWEPT, KV_STOPPED, KV_FAILED = "orders_swept", "orders_stopped", "orders_failed"
KV_TRIED = "orders_tried"               # WO74 7e: {site: when its last sweep started reading} — the FLOOR's clock
KV_OPEN = "orders_open"                 # WO66: {site: its last sweep's orders to ship or waiting for their scan}
# WO72 (live 2026-11-22 → 29: Vinted's orders read failed for a week, said once): the failures in a row, since when,
# the NY day the daily line was said, and what the last good read saw ({site: {order id: via}}, its sales' ids)
KV_FAILS, KV_SINCE, KV_WARNED, KV_SEEN = "orders_fails", "orders_failing_since", "orders_warned", "orders_seen"
WARN_AFTER = 2                          # failures in a row before the daily private line
SWEEP_LOCK = threading.Lock()           # one site at a time: the Poshmark thread and the extension sites alike
STOP_PAGES = ("login", "captcha", "block", "verify", "challenge")   # WO56: a "Just a moment" that stayed 2 minutes
LABEL = {"poshmark": "Poshmark", "depop": "Depop", "vinted": "Vinted"}
SEND = ("order_id", "status", "status_text", "title", "price", "sold_at", "listing_id", "listing_url", "sku",
        "shipped_at", "delivered_at", "completed_at", "label_at",
        "sale_id", "via", "read_at")    # WO72: the sale an untied row is (by its title), how and when it was read
#                                         — what leaves the Mac for the API: never a buyer field

# What each site's status words mean (WO38 §1): Poshmark's display_status (and its unit status), Depop's list words,
# Vinted's sentences — anything else is unknown: those orders are left as they are, and the words told once.
# WO49 (the probe of 2026-10-24): the sales JSON's display_status of a just-sold order is "Sold" — the page draws it as
# "Awaiting Shipment"; unknown here, every fresh Poshmark sale was dropped by the sweep ("no known status")
POSHMARK_STATUS = {"sold": "to_ship", "awaiting shipment": "to_ship", "shipped": "shipped", "in transit": "shipped",
                   "delivered": "delivered", "order complete": "completed", "order completed": "completed",
                   "completed": "completed", "order cancelled": "cancelled", "cancelled": "cancelled",
                   "canceled": "cancelled", "returned": "returned"}
POSHMARK_UNIT = {"shipped": "shipped", "delivered": "delivered", "received": "completed"}
DEPOP_STATUS = {"to ship": "to_ship", "in transit": "shipped", "shipped": "shipped", "delivered": "delivered",
                "completed": "completed", "canceled": "cancelled", "cancelled": "cancelled", "refunded": "returned"}
# Depop's receipts JSON: its status and its parcel's, "delivered_pending_feedback / DELIVERED" (live 2026-10-14) —
# read by their words, the strongest first
DEPOP_CODES = ((re.compile(r"\bcancel"), "cancelled"), (re.compile(r"\brefund|\breturn"), "returned"),
               (re.compile(r"\bcomplete|\bfeedback (left|given|received)\b"), "completed"),
               (re.compile(r"\bdelivered\b"), "delivered"),
               (re.compile(r"\bshipped\b|\bin transit\b|\bdispatched\b|\bout for delivery\b"), "shipped"),
               (re.compile(r"\bawaiting\b|\bto ship\b|\bnot shipped\b|\bpending shipment\b|\blabel created\b|"
                           r"\bpre transit\b|\bpaid\b"), "to_ship"))
VINTED_STATUS = ((re.compile(r"\bcompleted\b|\baccepted the item\b"), "completed"),
                 (re.compile(r"\bdelivered\b"), "delivered"),
                 (re.compile(r"\bshipped\b|\bon its way\b|\bin transit\b"), "shipped"),
                 (re.compile(r"\bcancel"), "cancelled"),
                 (re.compile(r"\brefund|\breturn"), "returned"),
                 # WO65 (live 2026-11-11: two of today's sales were dropped by every sweep as "a status I don't know",
                 # said once and then silent): a paid order waiting for its parcel
                 (re.compile(r"\bpayment successful\b|\bshipping label sent\b"), "to_ship"))
# WO65: Depop's refund before the parcel left ("refunded / AWAITING_SHIPPING", live 2026-11-11: Seven Wonders, the
# app shows "Canceled") is a cancelled sale; a refund after it shipped stays a return
DEPOP_LEFT = re.compile(r"\bshipped\b|\bin transit\b|\bdelivered\b|\bout for delivery\b|\bdispatched\b")
RANK = ("to_ship", "awaiting_scan", "shipped", "delivered", "completed")
# WO66 (live 2026-11-13, the Loft jacket the day she shipped 10 parcels): Poshmark makes a QR label the minute an item
# sells — "Shipping Label Created" on a sold order is NOT her label. What says she sent it and USPS hasn't scanned it
# yet: the order page's unit status "seller_shipped" with its shipment status still "Shipping Label Created" (its list
# then says "Shipped"); the first scan makes them "shipped" / "USPS in possession of item".
POSHMARK_SENT = "seller_shipped"
POSHMARK_LABEL_ONLY = re.compile(r"^\s*shipping label created\s*$", re.I)
OPEN = ("to_ship", "awaiting_scan")     # still to leave her hands, or waiting for the first scan


class Stopped(Exception):
    """The site showed a login / CAPTCHA / block / check page instead of its orders."""

    def __init__(self, page: str):
        super().__init__(f"{page} page")
        self.page = page


class Found(list):
    """A reader's orders, with where they came from (the extension: "json" | "page", and its note) for the log."""
    source: str | None = None
    note: str | None = None


class Yielded(Exception):
    """A posting job of the same site came while the sweep was reading: it goes first, the sweep comes back later."""


def status_of(site: str, text: str | None) -> str | None:
    """Ours (to_ship | shipped | delivered | completed | cancelled | returned) for a site's status words, or None."""
    words = re.sub(r"[\s_]+", " ", str(text or "")).strip().lower().rstrip(".!")      # TO_SHIP → "to ship"
    if site == "poshmark":
        return POSHMARK_STATUS.get(words)
    if site == "depop":
        if re.search(r"\brefund", words) and not DEPOP_LEFT.search(words):
            return "cancelled"
        return DEPOP_STATUS.get(words) or next((ours for pattern, ours in DEPOP_CODES if pattern.search(words)), None)
    return next((ours for pattern, ours in VINTED_STATUS if pattern.search(words)), None)


def enabled(s: Settings) -> bool:
    """On the Mac, with the sales API set up (nowhere to send them otherwise) and `orders.sweep` not turned off."""
    from thrift_agent import sales
    return s.is_prod and bool(s.get("orders.sweep", True)) and sales.api() is not None


def too_soon(db, site: str, now: datetime | None = None) -> datetime | None:
    """WO74 7e: when the site's next sweep may start, while its last one started less than FLOOR ago (else None). A
    start stamped in the future (a clock set back) holds nothing."""
    now = now or datetime.now(timezone.utc)
    tried = _when(_kv(db, KV_TRIED).get(site))
    if tried is None or tried > now or now - tried >= FLOOR:
        return None
    return tried + FLOOR


def due(db, site: str, now: datetime | None = None, tz: str = "America/New_York") -> bool:
    """The lid open, the site not stopped today (a login / CAPTCHA page), no failure in the last RETRY, no sweep of it
    started in the last FLOOR (WO74 7e), and: never read yet (from 8 AM), or the last sweep 6 hours old, or the day's
    first from 8 AM (WO54 §3: never inside the owner's quiet hours — post/parallel._sweep holds it from 8:20 to
    2:00 PM)."""
    now = now or datetime.now(timezone.utc)
    if power.lid_closed():
        return False
    local = now.astimezone(ZoneInfo(tz))
    if _kv(db, KV_STOPPED).get(site) == local.date().isoformat():
        return False
    failed = _when(_kv(db, KV_FAILED).get(site))
    if failed is not None and now - failed < RETRY:
        return False
    if too_soon(db, site, now) is not None:
        return False
    first = local.replace(hour=FIRST_HOUR, minute=0, second=0, microsecond=0)
    evening = local.replace(hour=EVENING[0], minute=EVENING[1], second=0, microsecond=0)
    last_look = local.replace(hour=LAST_LOOK[0], minute=LAST_LOOK[1], second=0, microsecond=0)
    last = _when(_kv(db, KV_SWEPT).get(site))
    if site == "poshmark":
        # WO74 §8 4 (the owner, 2026-12-11): Poshmark's sold orders read only when the 9 PM list needs them — once a
        # day at 8:30 PM, and WO66's 8:50 PM look while a parcel waits (its sales come from its emails); never while
        # Poshmark restricts the account (§8 6)
        from thrift_agent import poshpace
        if poshpace.restricted(db):
            return False
        if poshpace.on():
            if local >= last_look and (last is None or last < last_look) and _kv(db, KV_OPEN).get(site):
                return True
            return local >= evening and (last is None or last < evening)
    if last is None:
        return local >= first
    if local >= last_look and last < last_look and _kv(db, KV_OPEN).get(site):
        return True                                   # WO66: a parcel still to ship or waiting for its scan
    return now - last >= EVERY or (local >= first and last < first) or (local >= evening and last < evening)


async def sweep(s: Settings, db, site: str, read, now: datetime | None = None) -> dict:
    """One site's sweep, one site at a time (SWEEP_LOCK): `read()` gives its orders; their statuses are put in our
    words and the orders sent to the API (POST /orders; kept in the outbox when it doesn't answer). A login / CAPTCHA
    page stops this site's sweep for the day with ONE private line; a failure is tried again after RETRY. WO74 7e: two
    sweeps of a site never start closer than FLOOR, whatever asks (the poster's turns, `thrift orders --sweep`) — each
    start is recorded before the site is read, and one that stepped aside for a posting job is logged. Returns
    {"site", "status": swept | stopped | failed | busy | yielded | too_soon, …}."""
    from thrift_agent import sales, salestatus
    if not SWEEP_LOCK.acquire(blocking=False):
        return {"site": site, "status": "busy"}
    t0 = time.monotonic()
    try:
        start = now or datetime.now(timezone.utc)
        if (next_at := too_soon(db, site, start)) is not None:
            return {"site": site, "status": "too_soon", "next": _iso(next_at),
                    "last": _kv(db, KV_TRIED).get(site)}
        _put(db, KV_TRIED, site, _iso(start))
        try:
            found = await read()
        except Stopped as e:
            stop_today(db, site, e.page)
            return {"site": site, "status": "stopped", "page": e.page}
        except Yielded:
            # a posting job of the site came first: the sweep comes back after FLOOR, not at the next idle turn
            db.log(None, "orders_yielded", {"site": site, "seconds": round(time.monotonic() - t0, 1),
                                            "next": _iso(start + FLOOR)})
            return {"site": site, "status": "yielded"}
        except Exception as e:  # noqa: BLE001 — tried again after RETRY; never the poster's end
            error = f"{type(e).__name__}: {e}"[:300]
            _put(db, KV_FAILED, site, _iso(now))
            failing(db, site, error, now)                                            # WO72: counted, said daily
            db.log(None, "orders_failed", {"site": site, "error": error})
            from thrift_agent import jobs
            jobs.failed(db, f"order_sweep:{site}", error)                            # WO52 §4
            salestatus.ask(db, site, now)                                            # WO72: each sale's own page
            return {"site": site, "status": "failed", "error": error}
        moment = now or datetime.now(timezone.utc)
        if any(not (raw.get("order_id") or raw.get("sale_id")) for raw in found):
            tie_by_title(db, site, found)                     # WO72: a row drawn without its order id (Vinted's list)
        orders, unknown = [], []
        for raw in found:
            order = {k: raw.get(k) for k in SEND}
            if not (order["order_id"] or order["sale_id"]):
                continue
            sold = _when(order["sold_at"])
            if sold is not None and moment - sold > RECENT:
                continue
            if not order["status"]:
                if order["status_text"]:
                    unknown.append(order["status_text"])
                continue
            order["via"] = order["via"] or "orders"
            order["read_at"] = order["read_at"] or _iso(moment)
            orders.append(order)
        for text in sorted(set(unknown)):
            unknown_status(db, site, text)
        sent = sales.call(db, "/orders", {"marketplace": site, "swept_at": _iso(moment), "orders": orders})
        _put(db, KV_SWEPT, site, _iso(moment))
        still = sum(1 for o in orders if o["status"] in OPEN)
        _put(db, KV_OPEN, site, str(still) if still else None)                       # WO66: the 8:50 PM look
        _put(db, KV_FAILED, site, None)
        working(db, site, orders)                                                    # WO72: what it saw
        salestatus.ask(db, site, moment)
        counts: dict[str, int] = {}
        for order in orders:
            counts[order["status"]] = counts.get(order["status"], 0) + 1
        from thrift_agent import jobs
        jobs.ok(db, f"order_sweep:{site}")                                            # WO52 §4
        db.log(None, "orders_swept", {"site": site, "orders": len(orders), "statuses": counts, "sent": sent,
                                      "seconds": round(time.monotonic() - t0, 1),
                                      "source": getattr(found, "source", None), "note": getattr(found, "note", None)})
        return {"site": site, "status": "swept", "orders": len(orders), "statuses": counts, "sent": sent}
    finally:
        SWEEP_LOCK.release()


def unknown_status(db, site: str, text: str) -> None:
    """A status in words we don't know: ONE private line per wording (notify never says a text twice); those orders /
    sales are left as they are."""
    from thrift_agent import notify
    notify.say(f"🔎 {LABEL[site]} shows an order status I don't know: “{mask(text)[:80]}” — those orders are left as "
               "they are.")


def read_state(db, site: str) -> dict:
    """WO72: the site's sold-orders read as the per-sale reads judge it — its last success, its last failure, the
    failures in a row and since when, the day the daily line was said, and what the last good read saw."""
    seen = _kv(db, KV_SEEN).get(site) or {}
    fails = _kv(db, KV_FAILS).get(site)
    return {"ok_at": _when(_kv(db, KV_SWEPT).get(site)), "failed_at": _when(_kv(db, KV_FAILED).get(site)),
            "fails": int(fails) if str(fails or "").isdigit() else 0,
            "since": _when(_kv(db, KV_SINCE).get(site)), "warned_on": _kv(db, KV_WARNED).get(site),
            "seen": seen.get("orders") or {}, "seen_sales": set(seen.get("sales") or [])}


def working(db, site: str, orders: list[dict]) -> None:
    """A good read: the failures forgotten (a new run of them starts the daily line over) and what it saw kept."""
    _put(db, KV_FAILS, site, None)
    _put(db, KV_SINCE, site, None)
    _put(db, KV_WARNED, site, None)
    _put(db, KV_SEEN, site, {
        "orders": {str(o["order_id"]): o.get("via") or "orders" for o in orders if o.get("order_id")},
        "sales": sorted({o["sale_id"] for o in orders if o.get("sale_id")})})


def failing(db, site: str, error: str, now: datetime | None = None, tz: str = "America/New_York") -> bool:
    """WO72 §2 (the owner, 2026-11-29 — live, Vinted's read failed for a week and was said once): a failure counted;
    from the second in a row ONE private line a New York day while it lasts — the site, since when, the last error,
    and that each open sale is read from its own page meanwhile. True when it was said now."""
    from thrift_agent import notify
    now = now or datetime.now(timezone.utc)
    fails = read_state(db, site)["fails"] + 1
    _put(db, KV_FAILS, site, str(fails))
    if read_state(db, site)["since"] is None:
        _put(db, KV_SINCE, site, _iso(now))
    st = read_state(db, site)
    today = now.astimezone(ZoneInfo(tz)).date().isoformat()
    if fails < WARN_AFTER or st["warned_on"] == today:
        return False
    _put(db, KV_WARNED, site, today)
    since = st["ok_at"] or st["since"]
    words = f"since {_said_time(since, tz)}" if since else "yet"
    notify.say(f"⚠️ {LABEL[site]}'s sold orders haven't been read {words} — {fails} tries in a row failed (last: "
               f"{mask(error)[:120]}). Each open {LABEL[site]} sale is read from its own page meanwhile.")
    db.log(None, "orders_warned", {"site": site, "fails": fails, "since": _iso(since) if since else None})
    return True


def _said_time(moment: datetime, tz: str = "America/New_York") -> str:
    local = moment.astimezone(ZoneInfo(tz))
    return f"{local:%a} {local:%b} {local.day}, {local.hour % 12 or 12}:{local:%M} {local:%p}"


def tie_by_title(db, site: str, found: list[dict]) -> int:
    """WO72: rows drawn without their order id (Vinted's "My orders" list since its JSON went away) — each tied to the
    ONE open sale of this site with that title (most of its words; never two candidates, never a guess), with that
    sale's own order id. The rest stay untied (left out). Returns how many were tied."""
    from thrift_agent import salestatus
    rows = [r for r in found if not (r.get("order_id") or r.get("sale_id"))]
    if not rows:
        return 0
    open_ = salestatus.open_sales(db, site) or []
    tied = 0
    for row in rows:
        title = str(row.get("title") or "")
        hits = [x for x in open_ if title and (same_words(title, x.get("title") or "", 0.8)
                                               or same_words(title, x.get("title_seen") or "", 0.8))]
        rivals = [r for r in rows if r is not row and same_words(str(r.get("title") or ""), title, 0.8)]
        if len(hits) == 1 and not rivals:
            row["sale_id"] = hits[0]["id"]
            row["order_id"] = row.get("order_id") or hits[0].get("order_id")
            tied += 1
    if tied or rows:
        db.log(None, "orders_tied_by_title", {"site": site, "rows": len(rows), "tied": tied})
    return tied


def stop_today(db, site: str, page: str, tz: str = "America/New_York") -> None:
    """A login / CAPTCHA / block / check page: this site's sweep stops for the day, and ONE line says so in the
    private chat (posting follows its own rules)."""
    from thrift_agent import humansteps, notify
    today = datetime.now(timezone.utc).astimezone(ZoneInfo(tz)).date().isoformat()
    if _kv(db, KV_STOPPED).get(site) == today:
        return
    _put(db, KV_STOPPED, site, today)
    if page in humansteps.HUMAN:
        # WO56: a sign-in, a code, a CAPTCHA or a "Just a moment" that stayed is the site's human step — ONE private
        # message for it (its page held, "reply show"), never a second line about the orders
        from thrift_agent import crosslist
        crosslist.block(db, site, f"{LABEL[site]}'s orders page: a {page} page", page)
        db.log(None, "orders_stopped", {"site": site, "page": page, "human_step": True})
        return
    what = {"login": "its login page", "captcha": "a CAPTCHA", "block": "a page that turns the Mac away",
            "verify": "a check page"}.get(page, f"a {page} page")
    notify.say(f"⏸ Can't read {LABEL[site]}'s orders today — it shows {what}. I'll try again tomorrow.")
    db.log(None, "orders_stopped", {"site": site, "page": page})


# ---- the readers: each site's own data, read only

def _recent(order: dict, now: datetime | None = None) -> bool:
    sold = _when(order.get("sold_at"))
    return sold is None or (now or datetime.now(timezone.utc)) - sold <= RECENT


def poshmark_order(row: dict) -> dict | None:
    """One row of Poshmark's own sales JSON (`data.sales_summary[]`) in our fields — its buyer, address and label
    never copied."""
    oid = str(row.get("id") or "")
    if not re.fullmatch(r"[0-9a-f]{24}", oid):
        return None
    text = str(row.get("display_status") or "")[:80]
    amount = row.get("total_price_amount")
    price = amount.get("val") if isinstance(amount, dict) else None
    return {"order_id": oid, "title": str(row.get("title") or "")[:200] or None, "price": _number(price),
            "sold_at": row.get("inventory_booked_at"), "status_text": text, "status": status_of("poshmark", text)}


def poshmark_detail(order: dict) -> dict:
    """An order's own page (`$_order_details.order`): our SKU, the listing, the exact shipped / delivered / accepted
    times, and the unit's status (shipped | delivered | received)."""
    items = order.get("line_items") or [{}]
    units = order.get("inventory_units") or [{}]
    item = items[0] if isinstance(items[0], dict) else {}
    unit = units[0] if isinstance(units[0], dict) else {}
    out = {"sku": item.get("sku") or None, "listing_id": item.get("product_id") or None,
           "shipped_at": unit.get("shipped_on") or None, "delivered_at": unit.get("delivered_on") or None,
           "completed_at": unit.get("received_at") or None}
    raw = str(unit.get("status") or "").lower()
    waiting = raw == POSHMARK_SENT and bool(POSHMARK_LABEL_ONLY.match(str(unit.get("shipment_status") or "")))
    return {**out, "unit_status": "awaiting_scan" if waiting else POSHMARK_UNIT.get(raw),
            "label_at": label_time(order) if waiting else None}


def label_time(order: dict) -> str | None:
    """When the order's QR label was made: the first 8 hex of its 24-hex id are its creation time (as a listing's)."""
    info = order.get("shipping_label_info") if isinstance(order, dict) else None
    qr = (info or {}).get("qr_code_label") if isinstance(info, dict) else None
    lid = str(qr.get("id") or "") if isinstance(qr, dict) else ""
    if not re.fullmatch(r"[0-9a-f]{24}", lid):
        return None
    return _iso(datetime.fromtimestamp(int(lid[:8], 16), timezone.utc))


def detail_first(order: dict) -> int:
    """WO66: which open Poshmark orders get their own page read first — to ship and the ones its list calls "Shipped"
    (her label only, or scanned?), then the rest on their way."""
    if order.get("status") == "to_ship" or str(order.get("status_text") or "").strip().lower() == "shipped":
        return 0
    return 1 if order.get("status") == "shipped" else 2


def furthest(*statuses: str | None) -> str | None:
    """The furthest along of these (to_ship < shipped < delivered < completed); cancelled / returned win."""
    for final in ("cancelled", "returned"):
        if final in statuses:
            return final
    known = [x for x in statuses if x in RANK]
    return max(known, key=RANK.index) if known else None


MORE_ANSWERS = 3.0                 # WO49: after the first sales answer, the page's other ones this long


async def read_poshmark(ctx, yield_to=None, timeout: float = 25.0) -> list[dict]:
    """Poshmark's sold orders, read only, in a NEW page of its own browser (never a posting page): the seller hub's
    own sales JSON as the page receives it (nothing is asked again), then the open orders' own pages (≤ DETAILS) for
    their exact times and our SKU. A login page → Stopped; a CAPTCHA → Stopped; `yield_to()` true between loads (a
    posting job is waiting) → Yielded."""
    page = await ctx.new_page()
    got: list = []

    def on_response(resp) -> None:
        # WO49 (live 2026-10-21 → 24: three Poshmark sales never seen — every order the sweep ever read was shipped,
        # delivered, complete or cancelled, an order appearing only once it shipped): EVERY sales answer the page
        # receives is read, not just the first, and their rows merged by order id
        if "/orders/sales" in resp.url and "json" in (resp.headers.get("content-type") or ""):
            got.append(resp)

    page.on("response", on_response)
    try:
        await page.goto(URLS["poshmark"], wait_until="domcontentloaded")
        end = time.monotonic() + timeout
        while not got and time.monotonic() < end:
            if re.search(r"/(login|signup)\b", page.url):
                raise Stopped("login")
            await asyncio.sleep(0.25)
        if got:                                           # the page's other sales calls (its tabs) a moment later
            await asyncio.sleep(MORE_ANSWERS)
        if not got:
            try:
                state = parse_state(await page.content())
            except ValueError:
                state = {}
            if state.get("showCaptcha") is True or state.get("showOneTimeLoginCaptcha") is True:
                raise Stopped("captcha")
            raise RuntimeError(f"Poshmark's sales list didn't load in {timeout:.0f} s ({page.url})")
        rows, ids = [], set()
        for resp in got:
            try:
                data = await resp.json()
            except Exception:  # noqa: BLE001 — an answer that can't be read is only skipped
                continue
            for r in ((data.get("data") or {}).get("sales_summary") or []) if isinstance(data, dict) else []:
                if isinstance(r, dict) and r.get("id") not in ids:
                    ids.add(r.get("id"))
                    rows.append(r)
        orders = [o for o in (poshmark_order(r) for r in rows) if o and _recent(o)]
        todo = sorted((o for o in orders if o["status"] not in ("completed", "cancelled", "returned")), key=detail_first)
        for order in todo[:DETAILS]:
            if yield_to is not None and yield_to():
                raise Yielded
            try:
                state = parse_state(await page.evaluate(FETCH_TEXT, f"/order/sales/{order['order_id']}"))
            except Exception:  # noqa: BLE001 — the list's status stands
                continue
            detail = poshmark_detail((state.get("$_order_details") or {}).get("order") or {})
            unit = detail.pop("unit_status")
            if unit == "awaiting_scan" and order["status"] in ("to_ship", "shipped"):
                order["status"] = "awaiting_scan"         # WO66: "Shipped" on the list, no scan on its own page
            else:
                order["status"] = furthest(order["status"], unit)
            order.update({k: v for k, v in detail.items() if v})
            order["via"] = "order page"                   # WO72: its own page read — the second way already
        return orders
    finally:
        await page.close()


async def read_extension(poster, site: str, timeout: float = 120.0) -> list[dict]:
    """Depop's / Vinted's sold orders, read only, by the extension's "orders" job in the Thrift Chrome's "Orders"
    window (ext/content/vinted.js / depop.js `orders`): Vinted's own JSON of the sold orders; Depop's receipts, else
    its list as drawn. The page sends only our fields; their status words are put in ours here."""
    ev = await poster._job("orders", {"orders_url": URLS[site], "sweep": True}, timeout)
    if ev.get("event") == "error":
        if ev.get("page") in STOP_PAGES:
            raise Stopped(ev["page"])
        raise RuntimeError(f"{ev.get('stage') or 'orders'}: {ev.get('message')}")
    out = Found()
    out.source, out.note = ev.get("source"), (ev.get("note") or "")[:300] or None
    for row in (ev.get("orders") or [])[:100]:
        if not isinstance(row, dict):
            continue
        order = {k: row.get(k) for k in ("order_id", "title", "price", "sold_at", "status_text", "listing_id",
                                         "listing_url", "shipped_at", "delivered_at", "completed_at")}
        order["order_id"] = str(order["order_id"] or "").strip()[:64] or None
        order["price"] = _number(order["price"])
        if not order["sold_at"] and row.get("sold_ago"):
            order["sold_at"] = ago(row["sold_ago"])
        order["status"] = status_of(site, order["status_text"])
        out.append(order)
    return out


# ---- WO72: ONE sale's own page (salestatus.py — the second way)

POSHMARK_ORDER_ID = re.compile(r"[0-9a-f]{24}")
POSHMARK_ORDER_KEYS = ("display_status", "status", "order_status", "state")


def poshmark_sale_status(order: dict) -> dict:
    """An order page's `$_order_details.order` as one sale's status: the unit's status and times (poshmark_detail),
    the order's own status words; a sold unit not yet sent is to ship; cancelled / returned words win."""
    detail = poshmark_detail(order)
    units = order.get("inventory_units") or [{}]
    unit = units[0] if isinstance(units[0], dict) else {}
    words = [str(order.get(k) or "") for k in POSHMARK_ORDER_KEYS if isinstance(order.get(k), str) and order.get(k)]
    raw_unit = str(unit.get("status") or "").lower()
    texts = [w for w in (*words, raw_unit, str(unit.get("shipment_status") or "")) if w]
    status = detail.pop("unit_status")
    if status is None and raw_unit in ("sold", "booked", "pending", "pending_shipment", "awaiting_shipment"):
        status = "to_ship"
    for word in (*words, raw_unit):
        w = word.strip().lower()
        if re.search(r"\bcancel", w):
            status = "cancelled"
        elif re.search(r"\breturn", w) and status != "cancelled":
            status = "returned"
        elif POSHMARK_STATUS.get(w) and status is None:
            status = POSHMARK_STATUS[w]
    return {"status": status, "status_text": mask(" / ".join(dict.fromkeys(texts)))[:120] or None,
            "via": "order page", **{k: v for k, v in detail.items() if v and k != "listing_id"}}


async def read_poshmark_sale(ctx, sale: dict, timeout: float = 25.0) -> dict:
    """ONE Poshmark sale's order page (`/order/sales/<id>`, the id its sale email named), in a NEW page of its own
    browser, read only: its state JSON — the unit's status, its times, our SKU — and nothing of the buyer. A login page
    → Stopped. No order id → nothing read (the sale's line says so)."""
    oid = str(sale.get("order_id") or "")
    if not POSHMARK_ORDER_ID.fullmatch(oid):
        return {"found": False, "note": "no Poshmark order id for this sale", "via": "order page"}
    page = await ctx.new_page()
    try:
        # as the sweep reads an order's page (read_poshmark): its HTML fetched from a Poshmark page — the page drawn in
        # a tab has no state left in it (live 2026-11-29 9:34 AM: "the order page carried no state" for both sales)
        await page.goto(URLS["poshmark"], wait_until="domcontentloaded", timeout=int(timeout * 1000))
        if re.search(r"/(login|signup)\b", page.url):
            raise Stopped("login")
        try:
            state = parse_state(await page.evaluate(FETCH_TEXT, f"/order/sales/{oid}"))
        except ValueError:
            return {"found": False, "error": "the order page carried no state", "via": "order page"}
        if state.get("showCaptcha") is True or state.get("showOneTimeLoginCaptcha") is True:
            raise Stopped("captcha")
        order = (state.get("$_order_details") or {}).get("order") or {}
        if not isinstance(order, dict) or not order:
            return {"found": False, "error": "no order on its page", "via": "order page"}
        return {"order_id": oid, "found": True, **poshmark_sale_status(order)}
    finally:
        await page.close()


def depop_slug(sale: dict) -> str | None:
    """The sale's Depop listing slug, from its listing id or address (what its receipt's line names)."""
    for value in (sale.get("listing_id"), sale.get("listing_url")):
        m = re.search(r"(?:/products/)?([a-z0-9]+(?:-[a-z0-9]+){2,})/?$", str(value or ""))
        if m:
            return m[1]
    return None


def sale_job(site: str, sale: dict, avoid_unread: bool = False) -> dict:
    """What the page needs to find ONE sale (ids and the sale time only — never a title or a name)."""
    job = {"id": sale.get("id"), "order_id": str(sale.get("order_id") or "") or None, "item_id": sale.get("item_id"),
           "sold_at": sale.get("sold_at")}
    if site == "depop":
        job["slug"] = depop_slug(sale)
    if site == "vinted":
        m = re.search(r"/items/(\d+)", str(sale.get("listing_url") or ""))
        job["listing_id"] = m[1] if m else (str(sale.get("listing_id") or "") if str(sale.get("listing_id") or "")
                                            .isdigit() else None)
        job["avoid_unread"] = avoid_unread
    return job


def sale_page(site: str, sale: dict) -> str:
    """The page the extension opens for ONE sale's read: Depop's sold-item page (its own receipt), else the site's
    sold orders (same site: the page's own cookies / token for its JSON)."""
    oid = str(sale.get("order_id") or "")
    if site == "depop" and oid.isdigit():
        return f"https://www.depop.com/sellinghub/sold-items/{oid}/"
    return URLS[site]


async def read_extension_sale(poster, site: str, sale: dict, db=None, timeout: float = 90.0) -> dict:
    """ONE Depop / Vinted sale's own data by the extension's "orders" job (`sale`: vinted.js / depop.js
    `saleStatus`), read only — its status words and their dates (see salestatus.py). A login / CAPTCHA page →
    Stopped."""
    from thrift_agent import salestatus
    avoid = db is not None and salestatus.marks_read(db)
    ev = await poster._job("orders", {"orders_url": sale_page(site, sale),
                                      "sale": sale_job(site, sale, avoid_unread=avoid)}, timeout)
    if ev.get("event") == "error":
        if ev.get("page") in STOP_PAGES:
            raise Stopped(ev["page"])
        return {"error": f"{ev.get('stage') or 'sale'}: {ev.get('message')}"[:300]}
    got = ev.get("sale") if isinstance(ev.get("sale"), dict) else {}
    text = (got.get("status_text") or "")[:120] or None
    status = status_of(site, text)
    out = {"status": status, "status_text": text, "via": got.get("via") or ("transaction" if site == "vinted"
                                                                             else "order page"),
           "order_id": str(got.get("order_id") or "") or None, "found": got.get("found", True),
           "unread": got.get("unread"), "maybe": got.get("maybe"), "unread_kept": got.get("unread_kept"),
           "error": got.get("error"), "note": got.get("note")}
    moved = got.get("shipment_updated_at") or got.get("updated_at")
    if got.get("shipped_at"):
        out["shipped_at"] = got["shipped_at"]
    elif status == "shipped" and moved:
        out["shipped_at"] = moved
    if got.get("delivered_at"):
        out["delivered_at"] = got["delivered_at"]
    elif status == "delivered" and moved:
        out["delivered_at"] = moved
    if status == "completed" and (got.get("updated_at") or moved):
        out["completed_at"] = got.get("updated_at") or moved
    return out


def ago(text: str, now: datetime | None = None) -> str | None:
    """"20 days ago" / "3 hours ago" / "yesterday" / "just now" as a time (Depop's list shows when an order sold that
    way), None when it says something else."""
    now = now or datetime.now(timezone.utc)
    t = str(text or "").strip().lower()
    if t in ("just now", "now", "today"):
        return _iso(now)
    if t == "yesterday":
        return _iso(now - timedelta(days=1))
    m = re.fullmatch(r"(?:an?|(\d+))\s+(minute|hour|day|week|month)s?\s+ago", t)
    if not m:
        return None
    n = int(m[1] or 1)
    days = {"minute": n / 1440, "hour": n / 24, "day": n, "week": 7 * n, "month": 30 * n}[m[2]]
    return _iso(now - timedelta(days=days))


async def maybe_sweep(s: Settings, db, site: str, read, gap: float | None = None, poster=None,
                      now: datetime | None = None) -> dict | None:
    """The site's sweep when it is due, between that site's own listings — on an idle turn (`gap` None) or inside the
    pause after a listing when at least BUDGET seconds of it are left, so a posting or take-down job of the same site
    always goes first and no listing waits for it. Never with PAUSE, or while the site's extension is away."""
    from thrift_agent.post import runner
    if not enabled(s) or (gap is not None and gap < BUDGET) or runner._paused(db):
        return None
    if poster is not None and not getattr(poster, "available", lambda: True)():
        return None
    if not due(db, site, now):
        return None
    return await sweep(s, db, site, read, now=now)


async def sweep_now(s: Settings, db, sites: list[str]) -> list[dict]:
    """`thrift orders --sweep`: each site read now, whether due or not (the poster stopped: its browser profile, the
    bridge's port), one site after another — the same sweep the poster runs between listings."""
    from thrift_agent.post import takedown
    ps, bridge, pw, ctx = await takedown._open(s, sites)
    out = []
    try:
        for mp in sites:
            if mp == "poshmark":
                out.append(await sweep(s, db, mp, lambda: read_poshmark(ctx)))
            else:
                out.append(await sweep(s, db, mp, lambda mp=mp: read_extension(ps[mp], mp)))
    finally:
        await takedown._close(bridge, pw, ctx)
    return out


def sweep_line(r: dict) -> str:
    """One line per site for the terminal."""
    site = LABEL.get(r.get("site"), r.get("site"))
    if r.get("status") == "swept":
        counts = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in sorted((r.get("statuses") or {}).items()))
        return (f"{site}: {r.get('orders', 0)} orders read ({counts or 'none'}) — "
                f"{'sent to the API' if r.get('sent') else 'kept to send when the API answers'}")
    if r.get("status") == "stopped":
        return f"{site}: stopped for today — it shows a {r.get('page')} page"
    if r.get("status") == "too_soon":                  # WO74 7e
        nxt = _when(r.get("next"))
        return (f"{site}: not read — its last sweep started under {int(FLOOR.total_seconds() // 60)} minutes ago; "
                f"the next from {_said_time(nxt) if nxt else 'later'}")
    return f"{site}: {r.get('status')}{(' — ' + r['error']) if r.get('error') else ''}"


def last_sweeps(db) -> dict[str, str]:
    """{site: when its orders were last read} — `thrift status`."""
    return dict(_kv(db, KV_SWEPT))


def _kv(db, key: str) -> dict:
    row = db.conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
    try:
        value = json.loads(row["value"]) if row else {}
    except ValueError:
        value = {}
    return value if isinstance(value, dict) else {}


def _put(db, key: str, site: str, value: object) -> None:
    data = _kv(db, key)
    if value is None:
        data.pop(site, None)
    else:
        data[site] = value
    db.conn.execute("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                    (key, json.dumps(data, sort_keys=True)))
    db.conn.commit()


def _when(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00")) if value else None
    except ValueError:
        return None
    return moment.replace(tzinfo=timezone.utc) if moment is not None and moment.tzinfo is None else moment


def _iso(moment: datetime | None) -> str:
    return (moment or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")


def _number(value) -> float | None:
    try:
        return float(str(value).replace("$", "").replace(",", "").strip()) if value not in (None, "") else None
    except ValueError:
        return None
