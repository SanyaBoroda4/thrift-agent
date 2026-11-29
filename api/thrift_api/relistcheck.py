"""WO71 — the eBay check before a relist (the owner, 2026-11-27: an item unsold 14 days after it is live everywhere
gets one 10% cut; unsold at day 30 it is deleted on every site and posted again as a NEW listing at her own price, and
the cycle starts over). The Mac does all of that; this is the one question it can't answer itself.

Right before the Mac ends one of ITS OWN eBay listings for a relist it asks `GET /ebay/relist-check?listing_id=<eBay
item id>` (its function key, as GET /ebay/token) two things only eBay's Trading API tells — asked here with the OAuth
user token, which never leaves Azure (unpaid.trading):

- **pending_offers** — how many buyers' Best Offers are still open on that listing (`GetBestOffers`: ItemID,
  BestOfferStatus Active): a listing is never ended under a buyer's open offer. The Mac's rule is "unreadable is never
  none", so the answer is 0 only when eBay itself says none — its answer for that item with no open offer in it, or its
  own "no best offers" error (`NO_OFFERS`: 20140, or a listing that takes no Best Offer) — a number when it lists them,
  and for ANYTHING else (no consent, eBay away, an error, an answer of another shape) `null` with a short
  `offers_error`: the Mac then leaves that listing as it is for the day.
- **free** — `used`: the listings started on the seller's account this calendar month, hers and the agent's together
  (`GetSellerList`: StartTimeFrom the month's first instant in eBay's Pacific time, StartTimeTo now, one entry a
  page — only its TotalNumberOfEntries is read); `limit`: eBay's free listings a month (ebay.free_limit: 250, or
  EBAY_FREE_LISTINGS). A relist is a new listing: past the limit each one costs an insertion fee.

Only counts leave this module. A Best Offer carries its buyer's id, email, address and message: of an offer only its
`Status` is read, and nothing of an answer is logged, stored or returned — a failure is eBay's error code, the HTTP
status or the error's type (the rule of ebay.py and unpaid.py).

VERIFIED on production (WO72, 2026-11-29: one read-only GetBestOffers call on each of three live listings of ours,
407356268345, 407356268788 and 407356268956 — report 83 had seen their pending_offers come back null):
- GetBestOffers takes `ItemID` + `BestOfferStatus` "Active" (`ASKED`) — and "All", and no status at all;
- a listing with no Best Offer answers Failure, one error: ErrorCode 20140, SeverityCode Error, ShortMessage "Best
  Offers Not Found.", LongMessage "No best offers found for your criteria." — the same for Active, All and no status,
  so it doesn't hang on the status asked: `NO_OFFERS` (it was 20136 before, a guess — eBay's docs give 20136 to
  RespondToBestOffer: "The Best Offers you are trying to decline are no longer available"). eBay's docs (Trading API
  "Errors by call" lists GetBestOffers' codes; "Errors by number" their words) add two codes of a listing no offer can
  be made on, also 0: 20138 "Sale not Best Offer enabled. — The listing is not Best Offer enabled." and 20801
  "BestOffer not applicable — Best Offer is not applicable for this item" (not seen live: ours all take offers). Any
  other code is not "none" — 20137 "Best Offer feature currently unavailable" among them.

UNVERIFIED — none of our listings had an offer, so an answer WITH offers is still eBay's documentation only (a wrong
guess here errs to `null`, the safe side):
- the offers come as `BestOfferArray/BestOffer/Status` beside `Item/ItemID` (or, grouped by item,
  `ItemBestOffersArray/ItemBestOffers` with the same two inside);
- "Active" brings every offer not settled yet — the ones waiting for HER answer too (their Status reads "Pending"). The
  one guess that could err to 0: if it left those out, ask "All" instead (one word, `ASKED`; eBay takes it);
- an offer is over when its Status is one of `CLOSED`; any other word (Pending, Active, Countered, Accepted, …) or
  none counts as open;
- GetSellerList takes `StartTimeFrom` / `StartTimeTo` + `Pagination/EntriesPerPage` 1 and answers
  `PaginationResult/TotalNumberOfEntries` (not called in WO72's check)."""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime
from zoneinfo import ZoneInfo

from . import core, ebay, unpaid, util
from .db import Database
from .util import ApiError, BadRequest

log = logging.getLogger(__name__)

ASKED = "Active"                         # the BestOfferStatus asked for — the offers not settled yet. "All" works here
#                                          too (the settled ones are left out below, by their Status)
# eBay's "no Best Offer on this listing", read as 0 — 20140 "Best Offers Not Found. No best offers found for your
# criteria." (VERIFIED live 2026-11-29, see the module); 20138 / 20801: a listing that takes no offer (eBay's docs)
NO_OFFERS = ("20140", "20138", "20801")
CLOSED = frozenset({"declined", "expired", "retracted", "adminended"})    # UNVERIFIED: a Best Offer that is over
MONTH_ZONE = ebay.DAY_ZONE               # eBay's month (its free listings, its invoice) is Pacific time
LISTING_ID = re.compile(r"\d{6,20}")


class Unreadable(Exception):
    """eBay answered, but not in a shape that says how many: never read as none. Its message is ours (no data)."""


def _why(error: BaseException) -> str:
    """A failure as it may be said: this package's own words for it (an HTTP status, eBay's error code, a type)."""
    return str(error)[:120] or type(error).__name__


# --- the two calls -------------------------------------------------------------------------------------------------

def open_offers(root: ET.Element, listing_id: str) -> int:
    """The open Best Offers in one GetBestOffers answer (unpaid.trading's root) for this listing. The answer must be
    about the item — it names it (`Item/ItemID`), or holds its `BestOfferArray`, or its group among several items —
    else Unreadable; so is "none" when the answer says there are offers on a page that wasn't read. Of an offer only
    its Status is looked at."""
    named = (root.findtext("Item/ItemID") or "").strip()
    if named and named != listing_id:
        raise Unreadable("GetBestOffers answered about another item")
    groups = [root] if named or root.find("BestOfferArray") is not None else []
    groups += [group for group in root.findall("ItemBestOffersArray/ItemBestOffers")
               if (group.findtext("Item/ItemID") or "").strip() == listing_id]
    if not groups:
        raise Unreadable("GetBestOffers: an answer without the item or its offers")
    offers = [offer for group in groups for offer in group.findall("BestOfferArray/BestOffer")]
    still_open = sum(1 for offer in offers if (offer.findtext("Status") or "").strip().lower() not in CLOSED)
    pages = (root.findtext("PaginationResult/TotalNumberOfPages") or "").strip()
    entries = (root.findtext("PaginationResult/TotalNumberOfEntries") or "").strip()
    if not still_open and ((pages.isdigit() and int(pages) > 1) or (entries.isdigit() and int(entries) > len(offers))):
        raise Unreadable("GetBestOffers: offers on a page that wasn't read")
    return still_open


def pending_offers(token: str, listing_id: str) -> int:
    """GetBestOffers for one listing: how many Best Offers on it are still open. 0 when eBay says there is none (its
    `NO_OFFERS` error and no other, or an answer for the item with no open offer in it). Raises for anything else:
    unpaid.TradingError (eBay's error codes), ebay.Refused / ebay.Unreachable, Unreadable."""
    try:
        root = unpaid.trading(token, "GetBestOffers", f"<ItemID>{unpaid._x(listing_id)}</ItemID>"
                                                      f"<BestOfferStatus>{ASKED}</BestOfferStatus>")
    except unpaid.TradingError as e:
        if e.codes and all(code in NO_OFFERS for code in e.codes):
            return 0
        raise
    return open_offers(root, listing_id)


def month_start(now: datetime) -> datetime:
    """The first instant of eBay's current calendar month (Pacific time), in UTC."""
    local = util.aware(now).astimezone(ZoneInfo(MONTH_ZONE))
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(util.UTC)


def listings_this_month(token: str, now: datetime) -> int:
    """GetSellerList: the seller's listings started since the month began — every one, hers and the agent's, live or
    ended since. One entry a page: only the total is read. Raises as `pending_offers` does."""
    root = unpaid.trading(token, "GetSellerList",
                          f"<StartTimeFrom>{unpaid._stamp(month_start(now))}</StartTimeFrom>"
                          f"<StartTimeTo>{unpaid._stamp(now)}</StartTimeTo>"
                          "<Pagination><EntriesPerPage>1</EntriesPerPage><PageNumber>1</PageNumber></Pagination>")
    total = (root.findtext("PaginationResult/TotalNumberOfEntries") or "").strip()
    if not total.isdigit():
        raise Unreadable("GetSellerList: an answer without its count")
    return int(total)


# --- GET /ebay/relist-check ------------------------------------------------------------------------------------------

def _ask(db: Database, job) -> tuple[object, str | None]:
    """(what eBay answered, None) — or (None, why not): never raising, never a guess."""
    try:
        return job(), None
    except ebay.Refused as e:
        if str(e) == "HTTP 401":                # the token eBay just gave is refused: the next ask mints another
            core.drop_setting(db, ebay.TOKEN + "user")
        return None, _why(e)
    except (ApiError, Unreadable) as e:
        return None, _why(e)
    except Exception as e:  # noqa: BLE001 — its type and place only (an answer's text could be in its message)
        log.error("relist check: a call failed: %s", util.where(e))
        return None, type(e).__name__


def check(db: Database, listing_id: object, now: datetime | None = None, mode: str | None = None) -> dict:
    """{"listing_id", "pending_offers": int | null, "offers_error": str | null, "free": {"used": int | null, "limit":
    int, "error": str | null}} — see the module. Only a missing listing_id is refused (400); everything eBay's side can
    do wrong is a `null` with its reason, never an HTTP error: the Mac reads null as "leave it for today"."""
    now = util.aware(now) if now is not None else util.utcnow()
    listing = str(listing_id or "").strip()
    if not listing:
        raise BadRequest("listing_id is required")
    out = {"listing_id": listing, "pending_offers": None, "offers_error": None,
           "free": {"used": None, "limit": ebay.free_limit(), "error": None}}
    token, why = _ask(db, lambda: ebay.access_token(db, "user", now, mode)["access_token"])
    if token is None:                           # eBay not set up, no consent, the token endpoint away
        out["offers_error"] = out["free"]["error"] = why
        return out
    if LISTING_ID.fullmatch(listing):
        out["pending_offers"], out["offers_error"] = _ask(db, lambda: pending_offers(token, listing))
    else:
        out["offers_error"] = "not an eBay item id"
    out["free"]["used"], out["free"]["error"] = _ask(db, lambda: listings_this_month(token, now))
    return out
