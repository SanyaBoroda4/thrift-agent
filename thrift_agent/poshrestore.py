r"""WO74 §9 — the day Poshmark lifts a restriction: what the restriction made the agent record wrongly is put right.

While her account was restricted (Poshmark's "Account restricted for 3 days", Mon 2026-12-07 7:31 PM New York) every
Poshmark listing answered 404 and her closet listed none. The photo check recorded them `delisted` "gone from
Poshmark (its own data: its listing page answers 404) — not relisted" (112 rows by Thu Dec 10). A take-down for a
sale elsewhere found its listing "gone already" (the Free People cami, sold on Depop Wed Dec 9). They were hidden, not
gone: on the day she is reinstated they are for sale again — the sold one too.

`thrift posh-restore` runs ONLY after the reinstatement (the owner's word; never before — every automated visit
during a restriction is a risk). First ONE read of her closet's public page: still `restricted`, no answer, or no
listing on it → nothing more is read and nothing changes. Then each row delisted since the restriction began, its
public listing one at a time, `PACE` seconds apart:
- for sale, and its item sold anywhere (a row of it `sold`, or a take-down of it handed to this Mac) → NOT restored:
  it is listed to come off Poshmark FIRST — by her in the app, or `thrift delist --item <item> --marketplace poshmark`
  on the owner's word (§9: "the listings on that list come down first, checked one by one");
- for sale, not sold → `posted` again (the error cleared; its address, id and posted_at kept), event `posh_restored`;
- 404 still → really gone (left `delisted`); Not for Sale → left (her signal); sold out → left, said; unreadable →
  left, said ("unknown") — run the command again.
`--apply` writes (without it nothing changes); `--say` sends ONE private line. Read only on Poshmark: pages read,
nothing clicked, typed or saved.

WO74 §8 (the owner, 2026-12-11): Poshmark is read only through the poster's own Chrome (poshread — never plain
HTTP), so this runs in its own process with that profile, the poster stopped: `bash deploy/gui_once.sh posh-restore`
(then `--apply`). And rather than ~115 listing pages, her CLOSET is read to its end by Poshmark's own paging
(imports.read_closet: ~3 pages): a row whose listing the closet shows is for sale; only the rows it doesn't show are
read one by one. `--apply` also records the restore (poshpace.note_restored: `thrift resume poshmark` needs it)."""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from thrift_agent import postcheck, poshread
from thrift_agent.db import DB

RESTRICTED_AT = "2026-12-08T00:31:20+00:00"     # Poshmark's email "Account restricted for 3 days" (Mon Dec 7, 7:31 PM NY)
PACE = 4.0                                       # seconds between two listing reads: one at a time, no burst
ID = re.compile(r"([0-9a-f]{24})(?:[/?#]|$)")

Get = Callable[[str], tuple]


@dataclass
class Plan:
    account: str = "unread"                      # "ok" | "restricted" | "unread" | "empty"
    why: str = ""
    restore: list = field(default_factory=list)  # (item, url)
    first_down: list = field(default_factory=list)   # (item, url, how it sold)
    gone: list = field(default_factory=list)
    left: list = field(default_factory=list)     # (item, url, why)
    unknown: list = field(default_factory=list)  # (item, url, why)

    def counts(self) -> dict:
        return {"restore": len(self.restore), "first_down": len(self.first_down), "gone": len(self.gone),
                "left": len(self.left), "unknown": len(self.unknown)}


def candidates(db: DB, since: str = RESTRICTED_AT) -> list[dict]:
    """Every Poshmark row recorded `delisted` at or after the restriction began: the photo check's "gone … 404" rows
    and the take-downs that found their listing "gone already" — hidden by the restriction, not gone."""
    return [dict(r) for r in db.conn.execute(
        "SELECT item_id, url, listing_id, error, updated_at FROM listings WHERE marketplace='poshmark' "
        "AND status='delisted' AND updated_at >= ? ORDER BY updated_at, item_id", (since,))]


def listing_id(row: dict) -> str | None:
    if row.get("listing_id") and re.fullmatch(r"[0-9a-f]{24}", row["listing_id"]):
        return row["listing_id"]
    m = ID.search(row.get("url") or "")
    return m.group(1) if m else None


SETTLED = ("done", "not_found", "sold")         # a take-down that ended (takedowns.status)


def sold_how(db: DB, iid: str, since: str = RESTRICTED_AT) -> str | None:
    """How the item is known sold: a row of it `sold` on some site, or a sale's take-down handed to this Mac since the
    restriction began — one from before it only while still open. A take-down that ended before the restriction
    belongs to an earlier sale that was cancelled and relisted (live 2026-12-13: the Seven Wonders top and the Edikted
    dress, sold and relisted in November, live everywhere when the restriction hid them — not to be taken down)."""
    r = db.conn.execute("SELECT marketplace FROM listings WHERE item_id=? AND status='sold' ORDER BY updated_at "
                        "LIMIT 1", (iid,)).fetchone()
    if r:
        return f"sold on {r[0].capitalize()}"
    t = db.conn.execute("SELECT marketplace FROM takedowns WHERE item_id=? AND (COALESCE(fetched_at, '') >= ? OR "
                        f"status NOT IN ({','.join('?' * len(SETTLED))})) ORDER BY fetched_at LIMIT 1",
                        (iid, since, *SETTLED)).fetchone()
    return f"a sale's take-down (from {t[0].capitalize()})" if t else None


def account(user: str, get: Get | None = None) -> tuple[str, str]:
    """ONE read of her closet's public page: ("ok" | "restricted" | "unread" | "empty", why)."""
    status, text, _ = (get or poshread.getter("restore"))(f"{postcheck.POSH}/closet/{user}?sort_by=added_desc")
    if status != 200:
        return "unread", "no answer" if status is None else f"HTTP {status}"
    st = postcheck._state(text).get("$_closet") or {}
    user_status = (((st.get("closetUserInfo") or {}).get("data") or {}).get("status") or "").lower()
    if user_status == "restricted":
        return "restricted", "Poshmark's own data: the account's status is 'restricted'"
    data = (st.get("listingsPostData") or {}).get("data")
    if not isinstance(data, list) or not data:
        return "empty", "her closet lists no listing"
    return "ok", f"status '{user_status or 'not given'}', {len(data)} listings on its first page"


def plan(db: DB, user: str, get: Get | None = None, since: str = RESTRICTED_AT, pace: float = PACE,
         limit: int | None = None, sleep: Callable[[float], None] = time.sleep) -> Plan:
    out = Plan()
    get = get or poshread.getter("restore")
    out.account, out.why = account(user, get)
    if out.account != "ok":
        return out                               # nothing more is read while the account isn't back
    from thrift_agent import imports
    sleep(pace)
    closet = imports.read_closet(user, get=get, pace=pace, sleep=sleep)       # WO74: ~3 pages, not ~115
    shown = {str(x["id"]) for x in closet["rows"]} if closet.get("read") else set()
    out.why += f"; her closet read to its end: {len(shown)} listings for sale" if closet.get("complete") else (
        f"; her closet read in part ({closet.get('why') or 'not to its end'}): {len(shown)} listings for sale")
    rows = candidates(db, since)[:limit] if limit else candidates(db, since)
    singles = 0
    for row in rows:
        iid, url = row["item_id"], row.get("url")
        lid = listing_id(row)
        if lid is None:
            out.unknown.append((iid, url, "no Poshmark listing id on the row"))
            continue
        if lid in shown:                         # for sale (the closet shows only what is for sale)
            how = sold_how(db, iid, since)
            if how:
                out.first_down.append((iid, url, how))
            else:
                out.restore.append((iid, url))
            continue
        singles += 1
        if singles > 1:
            sleep(pace)
        seen = postcheck.posh_listing(lid, get=get)
        if not seen.get("read"):
            out.unknown.append((iid, url, seen.get("why") or "unreadable"))
        elif seen.get("gone"):
            out.gone.append((iid, url))
        else:
            inv = (seen.get("inventory") or "").lower()
            if inv == "available":
                how = sold_how(db, iid, since)
                if how:
                    out.first_down.append((iid, seen.get("url") or url, how))
                else:
                    out.restore.append((iid, seen.get("url") or url))
            elif "sold" in inv:
                out.left.append((iid, url, "Poshmark shows it sold"))
            else:
                out.left.append((iid, url, f"Poshmark shows it '{inv or 'not for sale'}'"))
    return out


def apply(db: DB, p: Plan) -> int:
    """The restorable rows back to `posted` (their error cleared; address, id and posted_at kept)."""
    if p.account != "ok":
        return 0
    for iid, url in p.restore:
        before = db.listing(iid, "poshmark")
        db.upsert_listing(iid, "poshmark", status="posted", error=None, **({"url": url} if url else {}))
        db.log(iid, "posh_restored", {"was": before["error"] if before is not None else None, "url": url})
    db.log(None, "posh_restore", {"counts": p.counts(), "account": p.why})
    return len(p.restore)


def line(p: Plan) -> str:
    """ONE private line."""
    if p.account != "ok":
        return f"Poshmark restore: nothing done — {p.why}."
    c = p.counts()
    head = (f"Poshmark restore: {c['restore']} listings for sale again recorded live · {c['gone']} really gone · "
            f"{c['left']} left as they are · {c['unknown']} unread (run it again)")
    if p.first_down:
        items = "; ".join(f"{iid} {url} ({how})" for iid, url, how in p.first_down)
        head += f" · TAKE OFF POSHMARK FIRST — sold elsewhere, for sale again there: {items}"
    return head + "."
