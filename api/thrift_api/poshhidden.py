"""WO74 §9 (the owner, 2026-12-11: "Run the §9 sold-elsewhere list now and every evening, and send it to the private
chat"): while Poshmark restricts her account, every listing there is hidden, not gone — and for sale again the moment
the restriction lifts. An item sold on Depop, Vinted or eBay since the restriction began whose Poshmark listing was
never really taken down must come off Poshmark FIRST, before a buyer finds it. Once a local day in the 19:00 hour, to
the private chat, while the episode is open — even when nothing is on the list ("none"), so a silent evening is never
an empty one.

The episode: settings `poshmark_restriction` {"since": ISO, "until": ISO | null}; without it, WO74's (since the
"Account restricted for 3 days" email, Mon Dec 7 7:31 PM New York, open). It ends with `until`, or by itself
MAX_DAYS after `since`.

An item is on the list when it sold on another site since the restriction's day began (not cancelled), its Poshmark
row exists, and no Poshmark take-down of it was DONE since the restriction began, and:
- its Poshmark row is still `posted` (hidden now, for sale again on reinstatement), or
- its Poshmark take-down since the restriction is not done — found "gone already" (`not_found`: hidden, not gone),
  waiting, running or failed, or
- its Poshmark row was recorded `delisted` "gone from Poshmark" since the restriction began (the 404s it made)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from . import core, deadlines, util
from .db import Database
from .util import iso, parse_time, site_name

EPISODE = "poshmark_restriction"            # settings: {"since", "until"}
DEFAULT = {"since": "2026-12-08T00:31:20+00:00", "until": None}      # WO74: the email of Mon Dec 7, 7:31 PM New York
MAX_DAYS = 45
HOUR = 19
SAID = "poshmark_hidden_said"                # settings: the local day the list went
OTHER_SITES = ("depop", "vinted", "ebay")
GONE = "gone from poshmark"


def episode(db: Database) -> dict | None:
    """{"since": datetime, "until": datetime | None} of the restriction, or None when unreadable."""
    raw = core.setting(db, EPISODE)
    try:
        got = json.loads(raw) if raw else DEFAULT
    except ValueError:
        got = DEFAULT
    if not isinstance(got, dict):
        return None
    since = parse_time(got.get("since"))
    return {"since": since, "until": parse_time(got.get("until"))} if since else None


def open_now(ep: dict | None, now: datetime) -> bool:
    if ep is None or now < ep["since"]:
        return False
    if ep["until"] is not None and now >= ep["until"]:
        return False
    return now - ep["since"] <= timedelta(days=MAX_DAYS)


def hidden(db: Database, since: datetime) -> list[dict]:
    """The items sold elsewhere since the restriction's day began whose Poshmark listing it only hid (the module's
    rules), the oldest sale first: [{item_id, title, sold_on, sold_at, why, url}]."""
    day_start = deadlines.local(since).replace(hour=0, minute=0, second=0, microsecond=0)
    marks = ", ".join("?" * len(OTHER_SITES))
    out, seen = [], set()
    for s in db.query(f"SELECT s.id, s.marketplace, s.item_id, s.title_seen, s.listing_id, s.sold_at, "
                      f"l.status AS posh_status, l.error AS posh_error, l.updated_at AS posh_updated, "
                      f"l.url AS posh_url FROM sales s JOIN listings l ON l.item_id = s.item_id "
                      f"AND l.marketplace = 'poshmark' WHERE s.marketplace IN ({marks}) AND s.item_id IS NOT NULL "
                      f"AND s.status NOT IN ('cancelled', 'merged') AND s.sold_at >= ? ORDER BY s.sold_at, s.id",
                      (*OTHER_SITES, iso(day_start))):
        if s["item_id"] in seen:
            continue
        tasks = db.query("SELECT status FROM delist_tasks WHERE item_id = ? AND marketplace = 'poshmark' "
                         "AND created_at >= ? ORDER BY created_at DESC", (s["item_id"], iso(day_start)))
        statuses = {t["status"] for t in tasks}
        if "done" in statuses:
            continue                                  # taken down for real (Not for Sale)
        updated = parse_time(s["posh_updated"])
        gone = (s["posh_status"] == "delisted" and GONE in str(s["posh_error"] or "").lower()
                and updated is not None and updated >= since)
        if "not_found" in statuses:
            why = "its take-down found it \"gone already\" — hidden by the restriction"
        elif statuses & {"pending", "running", "failed"}:
            why = "its take-down isn't done"
        elif s["posh_status"] == "posted":
            why = "still recorded live on Poshmark"
        elif gone:
            why = "recorded gone during the restriction — hidden, not gone"
        else:
            continue
        seen.add(s["item_id"])
        out.append({"item_id": s["item_id"], "title": core._title(db, s["item_id"], s["title_seen"], s["listing_id"]),
                    "sold_on": s["marketplace"], "sold_at": parse_time(s["sold_at"]), "why": why,
                    "url": s["posh_url"]})
    return out


def text(items: list[dict], since: datetime) -> str:
    head = f"📋 Poshmark restricted since {core.local_text(since)}."
    if not items:
        return f"{head} Sold elsewhere since then and still on Poshmark: none."
    lines = [f"{head} Sold elsewhere since then, but still on Poshmark (hidden now, for sale again the moment it "
             f"lifts) — take each off Poshmark first ({len(items)}):"]
    for it in items:
        when = core.local_text(it["sold_at"]) if it["sold_at"] else "?"
        lines.append(f"• {it['title']} — sold on {site_name(it['sold_on'])} {when}; {it['why']}"
                     + (f" · {it['url']}" if it["url"] else ""))
    return "\n".join(lines)


def evening(db: Database, now: datetime | None = None, mode: str | None = None) -> dict:
    """The list once a local day in the HOUR hour while the episode is open: {"sent": bool, "items": n} or why not."""
    now, mode = (util.aware(now) if now else util.utcnow()), mode or util.mode()
    if mode == "off":
        return {"sent": False, "why": "off"}
    local = deadlines.local(now)
    if local.hour != HOUR:
        return {"sent": False, "why": f"runs in the {HOUR}:00 hour New York time"}
    ep = episode(db)
    if not open_now(ep, now):
        return {"sent": False, "why": "no Poshmark restriction open"}
    day = local.date().isoformat()
    items = hidden(db, ep["since"])
    out = core.Outbox(now, mode)
    with db.tx():
        if core.setting(db, SAID) == day:
            return {"sent": False, "why": "sent today"}
        core.put_setting(db, SAID, day)
        out.ops(text(items, ep["since"]))
    out.flush()
    return {"sent": True, "items": len(items)}
