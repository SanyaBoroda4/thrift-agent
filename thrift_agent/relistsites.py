"""WO71 — each site's side of the 30-day relist (thrift_agent/relistcycle.py): how a listing is LOOKED AT before its
delete (the site's own data: is it ours, is it sold, is a buyer in the middle of it), how its delete is PRACTISED
(the dialog opened, its buttons recorded, Cancel pressed) and how it is DELETED (the recorded dialog, pressed once,
gone by the site's own data). Every press is the site driver's (post/poshmark.py, post/ext_driver.py,
ebay/poster.py); this file only decides.

A look answers {"state": "live" | "sold" | "gone" | "other", "ours": True | False, "busy": [why…], "reserved":
[why…], "interest": [why…], "unknown": [why…], "hold": [why…], "why", "until"}. The owner's rule (2026-11-27, "if
there is any doubt, it is always better to delete and relist"): ONLY a real deal in progress waits —
- `busy`: a live open offer (Poshmark's open offers, Depop's offers, an offer in a Vinted conversation of the last 3
  days, an eBay Best Offer pending) — the site waits for it, 2 days at most (relistcycle.OFFER_WAIT);
- `reserved`: reserved / a pending sale — the site waits while it is;
- `interest` (a buyer's bundle, comment or conversation) and `unknown` (anything unreadable) are recorded only: the
  listing is deleted and posted again all the same;
- `ours` False: the site's listing at our recorded address doesn't show OUR title (another listing, or a title she
  rewrote) — never deleted, reported once;
- `hold` (eBay): this month's free listings used up — a new listing would cost its fee: next month (`until`).

`unread(db)`: why the site's buyers' interest can't be read AT ALL yet (a reader not recorded on the live site) —
the cycle then deletes nothing there. Recorded 2026-11-27:
- Poshmark's PUBLIC listing page carries `active_buyer_offer_count`, `comments` (each with its time and author) and
  `inventory.status`; a buyer's BUNDLE is not in it (the seller's own pages hold it) — not recorded yet.
- Vinted: the wardrobe JSON (reserved, hidden, closed, the title) and the inbox (a conversation is matched by the
  listing's photos; its `updated_at`, and whether its last word names an offer).
- Depop: its listing page says live / sold / gone, its /manage/ page the SKU (ours: the item's id); its offers and
  messages are not recorded yet.
- eBay: thrift-api's `GET /ebay/relist-check` (the Best Offers still open on the listing, the month's listings)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from thrift_agent import handedits
from thrift_agent.db import DB, loads

INTEREST = timedelta(days=3)
CANCEL_WORDS = ("cancel", "no", "keep", "keep listing", "go back", "back", "close", "never mind", "nevermind",
                "not now")
READERS = "relist_readers"               # kv: {site: {"at", "what"}} — an interest reader recorded on the live site


def _when(value) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(float(value), timezone.utc)
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, OSError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _fields(listing) -> dict:
    """The fields the site's form was given for this listing (the row's `fields_json`), {} when none are kept."""
    try:
        return loads(listing["fields_json"]) or {}
    except (KeyError, IndexError, TypeError, ValueError):
        return {}


def recorded(db: DB, site: str) -> dict | None:
    return (loads(db.kv_get(READERS)) or {}).get(site)


def confirm_button(window: dict | None) -> str | None:
    """The dialog's delete button as the practice run recorded it: the ONE button that isn't a cancel — None when the
    record shows none or several (never a guess)."""
    others = [b for b in (window or {}).get("buttons") or [] if b and str(b).strip().lower() not in CANCEL_WORDS]
    return str(others[0]) if len(others) == 1 else None


def practice_ok(window: dict | None, closed: bool, still_live: bool | None) -> tuple[bool, str | None]:
    """A practice run passed: a dialog with exactly one delete button and a cancel, Cancel pressed and the dialog
    gone, the listing still live after."""
    buttons = [str(b) for b in (window or {}).get("buttons") or [] if b]
    if not buttons:
        return False, "no dialog came up"
    if confirm_button(window) is None:
        return False, f"its buttons aren't one delete and a cancel ({', '.join(buttons)})"
    if not any(b.strip().lower() in CANCEL_WORDS for b in buttons):
        return False, f"no cancel among its buttons ({', '.join(buttons)})"
    if not closed:
        return False, "Cancel didn't close the dialog"
    if still_live is False:
        return False, "the listing isn't live after the practice run"
    return True, None


class Adapter:
    name = ""
    needs_practice = True

    def unread(self, db: DB) -> str | None:
        return None

    async def look(self, s, db, poster, ctx, listing, title: str, now: datetime) -> dict:
        raise NotImplementedError

    async def practice(self, s, db, poster, ctx, listing, shots) -> dict:
        raise NotImplementedError

    async def delete(self, s, db, poster, ctx, listing, record: dict, shots) -> dict:
        raise NotImplementedError


# ---------------------------------------------------------------- Poshmark

def posh_details(url: str) -> dict | None:
    """Poshmark's public listing page: its `listingDetails` (the page's own state) — {"gone": True} on 404 / 410, None
    when it can't be read."""
    from thrift_agent import poshread                # WO74 §8 4: the poster's own Chrome, never plain HTTP
    from thrift_agent.harvest import parse_state
    status, text, _ = poshread.get(url, "read")
    if status in (404, 410):
        return {"gone": True}
    if status != 200:
        return None
    try:
        d = (parse_state(text).get("$_listing_details") or {}).get("listingDetails") or {}
    except ValueError:
        return None
    return d or None


def posh_look(d: dict | None, title: str | list[str], now: datetime) -> dict:
    """What Poshmark's own page says of the listing (pure: `d` is `posh_details`' answer; `title`: ours — the item's,
    and its earlier ones while an edit of ours brings her new one there, handedits.titles)."""
    from thrift_agent.postcheck import title_key
    if d is None:                                    # doubt relists (the owner, 2026-11-27): ours by our record
        return {"state": "live", "ours": None, "busy": [], "reserved": [], "interest": [],
                "unknown": ["its page couldn't be read"]}
    if d.get("gone"):
        return {"state": "gone", "why": "Poshmark's page answers 404 (the photo check settles it)"}
    status = str((d.get("inventory") or {}).get("status") or "").lower()
    if status in ("sold_out", "sold"):
        return {"state": "sold"}
    reserved = status in ("reserved", "pending", "held", "sale_pending")
    if status != "available" and not reserved:
        return {"state": "other", "why": f"Poshmark shows it {status or 'in no state it names'}"}
    titles = [t for t in ([title] if isinstance(title, str) else title) if t]
    out: dict = {"state": "live", "ours": any(title_key(d.get("title")) == title_key(t) for t in titles), "busy": [],
                 "reserved": [], "interest": [], "unknown": []}
    if reserved:
        out["reserved"].append(f"Poshmark shows it {status}")
    if not out["ours"]:
        out["why"] = f"its title there is “{str(d.get('title'))[:60]}”"
    offers = d.get("active_buyer_offer_count")
    if offers is None:
        offers = (d.get("aggregates") or {}).get("active_buyer_offers")
    if offers is None:
        out["unknown"].append("its open offers aren't in Poshmark's data")
    elif int(offers) > 0:
        out["busy"].append(f"{int(offers)} open offer{'s' if int(offers) != 1 else ''}")
    comments = d.get("comments") if isinstance(d.get("comments"), list) else None
    count = d.get("comment_count")
    if comments is None or (count and not comments):
        out["unknown"].append("its comments aren't in Poshmark's data")
    else:
        seller = d.get("creator_id")
        recent = [t for c in comments if isinstance(c, dict) and c.get("creator_id") != seller
                  and (t := _when(c.get("created_at"))) is not None and now - t < INTEREST]
        if recent:
            out["interest"].append(f"a buyer's comment {max(recent).astimezone().strftime('%a %b %d')}")
    return out


class Poshmark(Adapter):
    name = "poshmark"

    def unread(self, db: DB) -> str | None:
        if not recorded(db, "poshmark"):
            return ("its buyers' interest (offers, comments, a buyer's bundle) isn't proven on the live site yet "
                    "(thrift relist-cycle --check-reader poshmark)")
        return None

    async def look(self, s, db, poster, ctx, listing, title, now):
        out = posh_look(await asyncio.to_thread(posh_details, listing["url"]),
                        [title, *handedits.titles(db, listing["item_id"])], now)
        if out.get("state") == "live" and hasattr(poster, "in_bundle"):
            held = await poster.in_bundle(ctx, listing["url"])        # True | False | None (unreadable)
            if held is None:
                out["unknown"].append("its buyers' bundles couldn't be read")
            elif held:
                out["interest"].append("it is in a buyer's bundle")
        elif out.get("state") == "live":
            out["unknown"].append("its buyers' bundles can't be read")
        return out

    async def practice(self, s, db, poster, ctx, listing, shots):
        got = await poster.delete_listing(ctx, listing["url"], practice=True, shots=shots)
        live = await asyncio.to_thread(posh_details, listing["url"])
        still = None if live is None else (not live.get("gone") and
                                           str((live.get("inventory") or {}).get("status") or "").lower() == "available")
        if got.get("gone") or still is False:
            return {"ok": False, "window": got.get("window") or {}, "deleted": True,
                    "why": "the listing was gone after the practice run", "shot": got.get("shot")}
        ok, why = practice_ok(got.get("window"), bool(got.get("closed")), still)
        return {"ok": ok, "why": why or got.get("error"), "window": got.get("window") or {}, "shot": got.get("shot")}

    async def delete(self, s, db, poster, ctx, listing, record, shots):
        text = confirm_button(record.get("window"))
        if not text:
            return {"gone": False, "dialog_differs": True, "error": "no recorded delete button"}
        got = await poster.delete_listing(ctx, listing["url"], practice=False, expect=record.get("window"),
                                          confirm_text=text, shots=shots)
        if got.get("dialog_differs") or not got.get("pressed"):
            return {"gone": bool(got.get("gone")), "dialog_differs": bool(got.get("dialog_differs")),
                    "error": got.get("error")}
        for _ in range(8):                               # Poshmark's public page may lag a moment behind the delete
            d = await asyncio.to_thread(posh_details, listing["url"])
            if d is not None and d.get("gone"):
                return {"gone": True}
            await asyncio.sleep(8)
        return {"gone": False, "error": "Delete pressed, but Poshmark's public page still shows the listing"}


# ---------------------------------------------------------------- Vinted

def vinted_look(info: dict, title: str | list[str], now: datetime) -> dict:
    """What Vinted's own data says (pure: `info` is ExtensionPoster.vinted_interest's answer; `title`: ours — the
    item's title, and the one Vinted's form was given when its rules made that another)."""
    from thrift_agent.post.ext_driver import same_title
    if info.get("gone"):
        return {"state": "gone", "why": "it isn't in Vinted's own list (the photo check settles it)"}
    if info.get("closed"):
        return {"state": "sold"}
    if info.get("hidden") or info.get("draft"):
        return {"state": "other", "why": "Vinted shows it hidden"}
    out: dict = {"state": "live", "ours": True, "busy": [], "reserved": [], "interest": [], "unknown": []}
    titles = [t for t in ([title] if isinstance(title, str) else title) if t]
    if info.get("title") is not None and not any(same_title(info.get("title"), t) for t in titles):
        out.update(ours=False, why=f"its title there is “{str(info.get('title'))[:60]}”")
    if info.get("reserved"):
        out["reserved"].append("it is reserved")
    talks = info.get("conversations")
    if talks is None:
        out["unknown"].append(f"its conversations couldn't be read ({info.get('inbox_error') or 'not given'})")
    elif int(talks) > 0:
        # an offer is made in a conversation; one that ended weeks ago is nobody in the middle of it any more
        latest = _when(info.get("latest"))
        if latest is None:
            out["unknown"].append("when its last conversation was isn't in Vinted's data")
        elif now - latest < INTEREST:
            day = latest.astimezone().strftime('%a %b %d')
            if int(info.get("offers") or 0) > 0:          # an offer made in the last 3 days: a deal in progress
                out["busy"].append(f"an offer in a conversation {day}")
            else:
                out["interest"].append(f"a buyer's conversation {day}")
    return out


class Vinted(Adapter):
    name = "vinted"

    async def look(self, s, db, poster, ctx, listing, title, now):
        return vinted_look(await poster.vinted_interest(listing["url"]),
                           [title, _fields(listing).get("title"), *handedits.titles(db, listing["item_id"])], now)

    async def practice(self, s, db, poster, ctx, listing, shots):
        if shots is not None:
            poster.shot = shots / f"{listing['item_id']}-vinted-{datetime.now():%Y%m%d-%H%M%S}-practice.png"
        out = await poster.vinted_practice_delete(listing["url"])
        after = await poster.vinted_interest(listing["url"])
        ok, why = practice_ok(out.get("window"), bool(out.get("closed")), not after.get("gone"))
        return {"ok": ok, "why": why, "window": out.get("window") or {}, "shot": out.get("shot")}

    async def delete(self, s, db, poster, ctx, listing, record, shots):
        from thrift_agent.post.base import NotStarted, PosterError
        text = confirm_button(record.get("window"))
        if not text:
            return {"gone": False, "dialog_differs": True, "error": "no recorded delete button"}
        if shots is not None:
            poster.shot = shots / f"{listing['item_id']}-vinted-{datetime.now():%Y%m%d-%H%M%S}-relist-delete.png"
        try:
            return {"gone": bool(await poster.vinted_delete(listing["url"], text))}
        except NotStarted:
            raise                                            # never started: the cycle's site waits (no failure)
        except PosterError as e:
            differs = "dialog has no" in str(e) or "no confirm text" in str(e)
            return {"gone": False, "dialog_differs": differs, "error": str(e)[:300]}


# ---------------------------------------------------------------- Depop

def depop_ours(iid: str, skus: list[str] | None, url: str, titles: list[str]) -> dict:
    """Is Depop's listing at our recorded address OURS (pure)? By the SKU its /manage/ page shows — the item's id, or
    "<id>-r<n>" of a listing posted again; another SKU there → not ours. No SKU shown at all (a listing from before
    the SKU was typed): its address must be made of our title's words. `skus` None: the page couldn't be read →
    {"ours": None}. (The address alone is no test: of the 98 live Depop listings on 2026-11-27 nine addresses differ
    from the title's words — Depop puts the brand first, writes "&" as "amp", and keeps the address of a title
    since reworded.)"""
    from thrift_agent.post.ext_driver import slug_matches
    if skus is None:
        return {"ours": None}
    if any(str(x) == iid or str(x).startswith(f"{iid}-r") for x in skus):
        return {"ours": True}
    if skus:
        return {"ours": False, "why": f"its SKU there is {', '.join(str(x) for x in skus[:3])}, not this item's"}
    if any(t and slug_matches(url, t) for t in titles):
        return {"ours": True}
    return {"ours": False, "why": "it shows no SKU and its address isn't our title's"}


DEPOP_PAGE = "https://www.depop.com/sellinghub/offers/"
DEPOP_OFFERS = "https://webapi.depop.com/presentation/api/v1/offers/me/products/"
DEPOP_TALKS = "https://webapi.depop.com/presentation/api/v1/conversations/?limit=24&unreadOnly=false"


def _cut(objects) -> bool:
    """The page's scrubber kept fewer than the list held ("<6 more>")."""
    return any(isinstance(x, str) and x.endswith("more>") for x in objects or [])


def depop_product_id(shop: dict | None, url: str) -> int | None:
    """Depop's own product number of our listing at `url` — from its shop list as the bulk read last saved it
    (<var>/shops/depop.json: each listing's id and slug)."""
    from thrift_agent.db import listing_id_from
    slug = listing_id_from("depop", url)
    for rec in (shop or {}).get("listings") or []:
        if isinstance(rec, dict) and slug and (rec.get("slug") == slug or listing_id_from("depop", rec.get("url")) == slug):
            try:
                return int(rec.get("id"))
            except (TypeError, ValueError):
                return None
    return None


def depop_interest_of(offers: dict | None, talks: dict | None, product_id: int | None, now: datetime) -> dict:
    """What Depop's own data says of one listing (pure; recorded live 2026-11-27):
    - offers `GET …/api/v1/offers/me/products/` → {"objects": [{"product_id", "offer_count", …}], "page_info":
      {"has_more"}}: the listings with an open offer;
    - conversations `GET …/api/v1/conversations/?limit=24` → {"objects": [{"product": {"id"}, "last_message_timestamp",
      "unread_count", "chat_meta_status", …}], "page_info": {"has_more"}}, the newest first.
    {"offers": n | None, "messages": n | None, "latest": iso | None, "error"} — None when it can't be told: never
    taken as "none" (a list not read to its end, an answer missing, no product number for the listing)."""
    out: dict = {"offers": None, "messages": None, "latest": None, "error": None}
    if product_id is None:
        out["error"] = "its Depop product number isn't in the shop's list"
        return out
    objs = (offers or {}).get("objects") if isinstance(offers, dict) else None
    if not isinstance(objs, list):
        out["error"] = "Depop's offers didn't answer"
    elif _cut(objs) or ((offers.get("page_info") or {}).get("has_more")):
        out["error"] = "Depop's offers weren't read to their end"
    else:
        hits = [o for o in objs if isinstance(o, dict) and str(o.get("product_id")) == str(product_id)]
        try:
            out["offers"] = sum(max(1, int(o.get("offer_count") or 1)) for o in hits)
        except (TypeError, ValueError):
            out["offers"] = len(hits)
    talks_list = (talks or {}).get("objects") if isinstance(talks, dict) else None
    if not isinstance(talks_list, list):
        out["error"] = out["error"] or "Depop's conversations didn't answer"
        return out
    rows = [o for o in talks_list if isinstance(o, dict)]
    mine = [o for o in rows if str((o.get("product") or {}).get("id")) == str(product_id)
            and o.get("chat_meta_status") != "DEPOP_OFFICIAL"]
    times = [t for o in mine if (t := _epoch(o.get("last_message_timestamp"))) is not None]
    newest_kept = min((t for o in rows if (t := _epoch(o.get("last_message_timestamp"))) is not None), default=None)
    complete = not _cut(talks_list) and not ((talks.get("page_info") or {}).get("has_more"))
    # the list is the newest first: cut short, it still tells about the last 3 days when its oldest kept is older
    if not complete and (newest_kept is None or now - newest_kept < INTEREST):
        out["error"] = out["error"] or "Depop's conversations weren't read far enough back"
        return out
    if mine and not times:
        out["error"] = out["error"] or "when its conversations were isn't in Depop's data"
        return out
    out["messages"] = len(mine)
    if times:
        out["latest"] = max(times).isoformat(timespec="seconds")
    if any(int(o.get("unread_count") or 0) > 0 for o in mine):
        out["unread"] = True
    return out


def _epoch(value) -> datetime | None:
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return _when(value)
    if v > 1e12:                                     # milliseconds
        v /= 1000.0
    return datetime.fromtimestamp(v, timezone.utc) if v > 0 else None


def shop_product(s, url: str) -> int | None:
    """Our Depop listing's product number from the shop list beside the DB (photocheck.save_shop), None without it."""
    import json as _json
    try:
        shop = _json.loads((s.path("db").parent / "shops" / "depop.json").read_text(encoding="utf-8")) if s else None
    except (OSError, ValueError):
        return None
    return depop_product_id(shop, url)


class Depop(Adapter):
    name = "depop"

    def unread(self, db: DB) -> str | None:
        if not recorded(db, "depop"):
            return ("its buyers' interest (offers, messages) isn't proven on the live site yet "
                    "(thrift relist-cycle --check-reader depop)")
        return None

    async def ours(self, poster, listing, title: str) -> dict:
        first = str(_fields(listing).get("description") or "").split("\n")[0].strip()
        skus = None
        if hasattr(poster, "_sku_on"):                   # the driver's own read of /manage/ (WO35): (ok, the SKUs shown)
            ok, shown = await poster._sku_on(poster.listing_address(listing["url"]) or listing["url"],
                                             listing["item_id"])
            skus = None if ok is None and not shown else list(shown)
        return depop_ours(listing["item_id"], skus, listing["url"], [title, first])

    async def look(self, s, db, poster, ctx, listing, title, now):
        state = await poster.depop_state(listing["url"])
        if state == "sold":
            return {"state": "sold"}
        if state != "live":
            return {"state": "gone", "why": "Depop's page for it is gone (the photo check settles it)"}
        out: dict = {"state": "live", "busy": [], "reserved": [], "interest": [], "unknown": []}
        out.update(await self.ours(poster, listing, title))
        if out.get("ours") is None:                      # its manage page couldn't be read: never taken as ours
            out["ours"] = True
            out["unknown"].append("its SKU on Depop's manage page couldn't be read")
        if hasattr(poster, "depop_interest"):
            got = await poster.depop_interest(listing["url"], shop_product(s, listing["url"]), now)
            if got.get("unread"):
                out["interest"].append("a buyer's message she hasn't read")
            if got.get("offers") is None:
                out["unknown"].append(f"its offers couldn't be read ({got.get('error') or 'not given'})")
            elif int(got["offers"]) > 0:
                out["busy"].append(f"{int(got['offers'])} open offer{'s' if int(got['offers']) != 1 else ''}")
            if got.get("messages") is None:
                out["unknown"].append("its messages couldn't be read")
            elif (latest := _when(got.get("latest"))) is not None and now - latest < INTEREST:
                out["interest"].append(f"a buyer's message {latest.astimezone().strftime('%a %b %d')}")
        else:
            out["unknown"].append("its offers and messages can't be read")
        return out

    async def practice(self, s, db, poster, ctx, listing, shots):
        if shots is not None:
            poster.shot = shots / f"{listing['item_id']}-depop-{datetime.now():%Y%m%d-%H%M%S}-practice.png"
        out = await poster.practice_delete(listing["url"])
        ok, why = practice_ok(out.get("window"), bool(out.get("closed")), out.get("state_after") == "live")
        return {"ok": ok, "why": why, "window": out.get("window") or {}, "shot": out.get("shot")}

    async def delete(self, s, db, poster, ctx, listing, record, shots):
        if shots is not None:
            poster.shot = shots / f"{listing['item_id']}-depop-{datetime.now():%Y%m%d-%H%M%S}-relist-delete.png"
        got = await poster.delist(listing["url"])            # True: deleted · None: gone already · "sold"
        if got == "sold":
            return {"gone": False, "sold": True}
        return {"gone": got is True or got is None}


# ---------------------------------------------------------------- eBay

def ebay_look(live, check: dict | None, title: str, ours: bool, now: datetime) -> dict:
    """What eBay's own data says (pure: `live` is the listing read by the Listing API, `check` thrift-api's
    /ebay/relist-check answer or None when it couldn't be asked)."""
    if live is None:
        return {"state": "gone", "why": "eBay's Listing API doesn't return it (the photo check settles it)"}
    if getattr(live, "was_sold", False) or (getattr(live, "sold", 0) or 0) > 0:
        return {"state": "sold"}
    if str(getattr(live, "status", "") or "").upper() != "ACTIVE":
        return {"state": "other", "why": f"eBay shows it {getattr(live, 'status', None) or 'in no state it names'}"}
    out: dict = {"state": "live", "ours": bool(ours), "busy": [], "reserved": [], "interest": [], "unknown": [],
                 "hold": []}
    if not ours:
        out["why"] = "its SKU isn't the item's"
    if not check:
        out["unknown"].append("thrift-api didn't answer about its offers")
        return out
    pending = check.get("pending_offers")
    if pending is None:
        out["unknown"].append(f"its Best Offers couldn't be read ({check.get('offers_error') or 'not given'})")
    elif int(pending) > 0:
        out["busy"].append(f"{int(pending)} Best Offer{'s' if int(pending) != 1 else ''} pending")
    free = check.get("free") or {}
    used, limit = free.get("used"), free.get("limit")
    if used is None or not limit:
        out["unknown"].append(f"this month's eBay listings couldn't be counted ({free.get('error') or 'not given'})")
    elif int(used) >= int(limit):
        out["hold"].append(f"this month's {int(limit)} free listings are used up — a new one would cost its fee")
        first = (now.astimezone().replace(day=1, hour=0, minute=5, second=0, microsecond=0) + timedelta(days=32))
        out["until"] = first.replace(day=1).astimezone(timezone.utc)
    return out


class Ebay(Adapter):
    name = "ebay"
    needs_practice = False                   # no dialog: eBay's endListing, used live by thrift-api at every sale

    async def look(self, s, db, poster, ctx, listing, title, now):
        from thrift_agent import sales
        from thrift_agent.db import listing_id_from
        lid = listing_id_from("ebay", listing["url"]) or listing["listing_id"]
        live = await poster.client.read_one(str(lid))
        check = None
        api = sales.api()
        if api is not None:
            try:
                check = await asyncio.to_thread(api.get, "/ebay/relist-check", {"listing_id": str(lid)})
            except sales.ApiError:
                check = None
        return ebay_look(live, check, title, poster.ours(live, listing["item_id"]) if live is not None else False, now)

    async def practice(self, s, db, poster, ctx, listing, shots):
        return {"ok": True, "window": {}, "why": None}

    async def delete(self, s, db, poster, ctx, listing, record, shots, sleep=asyncio.sleep):
        got = await poster.delist(listing["url"])            # True: ended · None: gone already · "sold"
        if got == "sold":
            return {"gone": False, "sold": True}
        if got is not True and got is not None:
            return {"gone": False, "error": "eBay didn't end it"}
        # live 2026-12-14 12:32 AM (the first eBay relists): for several seconds after endListing answered ENDED,
        # eBay's own reads — the listing by its id and the SKU search — still showed it ACTIVE, and the queue's
        # "never twice" check took the old listing for the new one (up to ten times for one item). Gone once eBay's
        # own data agrees, EBAY_SETTLE_S at most; after that endListing's own answer stands
        await settled_end(poster, listing, sleep)
        return {"gone": True}


EBAY_SETTLE_S = 90                           # how long eBay's reads may lag behind an endListing (seen: ~20 s)
EBAY_SETTLE_EVERY = 5


async def settled_end(poster, listing, sleep=asyncio.sleep) -> bool:
    """After an endListing: True once eBay's read by id AND its SKU search no longer show the listing for sale; False
    when they still do after EBAY_SETTLE_S (each look EBAY_SETTLE_EVERY apart)."""
    from thrift_agent.db import listing_id_from
    lid = str(listing_id_from("ebay", listing["url"]) or listing["listing_id"] or "")
    for _ in range(max(1, EBAY_SETTLE_S // EBAY_SETTLE_EVERY)):
        try:
            live = await poster.client.read_one(lid)
            found = await poster.client.by_sku(listing["item_id"])
        except Exception:  # noqa: BLE001 — a read that failed proves nothing either way: look again
            live, found = None, None
        if found is not None and (live is None or not live.for_sale) and \
                not any(x.listing_id == lid and x.for_sale for x in found):
            return True
        await sleep(EBAY_SETTLE_EVERY)
    return False


ADAPTERS: dict[str, Adapter] = {"poshmark": Poshmark(), "depop": Depop(), "vinted": Vinted(), "ebay": Ebay()}
