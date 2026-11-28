"""Her hand edits are the item's truth (the owner, 2026-11-27: "when she edits a listing's title, brand or description
by hand on any site, her version becomes the item's truth. Bring it to the other sites, and keep it on every relist.
Tell me in the private chat each time that happens.").

The photo check reads each live listing from its site's own data — Poshmark's public JSON (title, description, brand),
Vinted's wardrobe (title, brand), Depop's products JSON (the description; its first line is the title) — and hands it
to `seen`. A value there that is none of ours — not what we set on that site now, nor any value of ours before
(`was`: an edit of ours that hasn't landed yet shows the old one) — with no text / brand edit of ours under way on that
listing, is hers. `adopt` then:
- queues ONE text / brand edit on every OTHER live site of the item, each carrying what that site shows now (a site
  where she changed it by hand too is left as it is — edits.run_one's check);
- makes it the item's own: items.owner_title / owner_brand, the Poshmark render (every relist posts from it: Poshmark's
  own new listing, the Depop / Vinted titles), every site's mapped fields (their relists' description and brand), and
  the ledger items.hand_edits {kind: {value, site, at, was}};
- puts back in line a relist (WO71) that left a listing as "not ours" for her title: with her title the item's own, it
  is ours;
- says it privately ONCE.
A brand the site shows that is one of our names for the item (a site's spelling, a parent, the weekly brand look's
own edit) is no edit of hers; an EMPTY brand is never taken (a site's fallback — Depop "Other", Vinted "List without
brand", Poshmark empty — is ours). eBay's read carries no title (not compared). `thrift hand-edits --scan` lists
every difference now (nothing changed); `--apply [--item <id>]` adopts them.
"""
from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime

from thrift_agent.db import DB, loads

KINDS = ("title", "brand", "description")
LABEL = {"poshmark": "Poshmark", "depop": "Depop", "vinted": "Vinted", "ebay": "eBay"}
WAS_MAX = 12                                   # the old values of ours kept per kind (never her text: only ours)


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(t: datetime) -> str:
    return t.astimezone(UTC).isoformat(timespec="seconds")


# ---------------------------------------------------------------- comparing


def text_key(text) -> str:
    """A text as compared: HTML entities read, line ends and runs of spaces as one, each line trimmed, a closing
    "Brand: X" line (WO59: Poshmark's description names a brand its list lacks) and Depop's closing hashtag lines left
    out — the site's own way of keeping a text is never her edit."""
    lines = [" ".join(line.split()) for line in html.unescape(str(text or "")).replace("\r\n", "\n").split("\n")]
    while lines and (not lines[-1] or lines[-1].startswith("#") or re.match(r"(?i)^brand: ", lines[-1])):
        lines.pop()
    return "\n".join(line for line in lines if line).strip()


def title_key(text) -> str:
    return " ".join(html.unescape(str(text or "")).split())


def depop_parts(description) -> tuple[str, str]:
    """Depop's description as (its first line — the title —, the rest without its closing hashtags)."""
    first, _, rest = str(description or "").replace("\r\n", "\n").strip().partition("\n")
    return first.strip(), text_key(rest)


def ours(s, db: DB, row) -> dict[str, list[str]]:
    """Every value of ours for this listing, per kind: what we set on this site now, the item's own, and the old
    values of ours kept in the ledger (`was`)."""
    from thrift_agent import brands
    it = db.item(row["item_id"])
    renders = (loads(it["renders"]) or {}) if it is not None and it["renders"] else {}
    posh = renders.get("poshmark") or {}
    fields = (loads(row["fields_json"]) or {}) if row["fields_json"] else {}
    ledger = _ledger(it)
    site = row["marketplace"]
    titles = [posh.get("title"), fields.get("title"), it["owner_title"] if it is not None else None]
    descs = [posh.get("description"), fields.get("description")]
    if site == "depop":
        first, rest = depop_parts(fields.get("description"))
        titles.append(first)
        descs = [rest, posh.get("description")]
    facts = (loads(it["facts"]) or {}) if it is not None and it["facts"] else {}
    brand_names = [posh.get("brand"), posh.get("brand_label"), fields.get("brand"), fields.get("brand_typed"),
                   *(fields.get("brand_candidates") or []), ((facts.get("brand") or {}).get("value")),
                   it["owner_brand"] if it is not None else None]
    names: list[str] = []
    for name in [b for b in brand_names if b and str(b).lower() != "none"]:
        names += brands.candidates(str(name), posh.get("brand_label"), brands.for_settings(s) if s is not None else None)
    out = {"title": titles, "description": descs, "brand": names}
    for kind in KINDS:
        entry = ledger.get(kind) or {}
        out[kind] = [str(v) for v in [*out[kind], entry.get("value"), *(entry.get("was") or [])] if v]
    return out


def _same(kind: str, a, b) -> bool:
    if kind == "brand":
        # the same name, or a site's longer form of ours that our own brand rule picked ("lululemon" → "lululemon
        # athletica", "FRAME" → "Frame Denim", "MONAT" → "MONAT GLOBAL": all three on Poshmark, read 2026-11-27)
        from thrift_agent import brands
        return bool(brands.key(a)) and (brands.key(a) == brands.key(b) or brands.extends(b, a) or brands.extends(a, b))
    if kind == "title":
        return title_key(a) == title_key(b)
    return text_key(a) == text_key(b)


def differences(s, db: DB, row, live: dict) -> dict[str, str]:
    """Her values on this listing ({kind: what the site shows}) — `live` is the site's own reading (title /
    description / brand, whichever it gives). Nothing while an edit of ours is under way there."""
    if _editing(db, row["item_id"], row["marketplace"]):
        return {}
    mine = ours(s, db, row)
    site = row["marketplace"]
    shown = dict(live)
    if site == "depop" and live.get("description") is not None:       # its first line is the title
        first, rest = depop_parts(live["description"])
        shown = {"title": first, "description": rest}
    out = {}
    for kind in KINDS:
        value = shown.get(kind)
        if value is None or not str(value).strip():
            continue                     # not read, or empty: a brand left empty is a site's fallback, never hers
        value = str(value).strip() if kind != "description" else text_key(value)
        if not mine[kind] and kind != "brand":
            continue                     # nothing of ours to compare with (an old listing): never a guess
        if any(_same(kind, value, m) for m in mine[kind]):
            continue
        out[kind] = value
    return out


def _editing(db: DB, iid: str, site: str) -> bool:
    return db.conn.execute("SELECT 1 FROM listing_edits WHERE item_id=? AND marketplace=? AND kind IN ('text', "
                           "'brand') AND status IN ('pending', 'saving', 'unconfirmed')", (iid, site)).fetchone() is not None


def _ledger(it) -> dict:
    if it is None or "hand_edits" not in it.keys() or not it["hand_edits"]:
        return {}
    return loads(it["hand_edits"]) or {}


# ---------------------------------------------------------------- taking it


def seen(s, db: DB, row, live: dict, now: datetime | None = None) -> dict:
    """The photo check's hook: her edit on this listing adopted (when the rule is on). Returns what was taken."""
    if not enabled(s) or row["status"] != "posted":
        return {}
    found = differences(s, db, row, live)
    if not found:
        return {}
    return adopt(s, db, row, found, now)


def enabled(s) -> bool:
    """settings `hand_edits.enabled` (the repo's config/settings.yaml)."""
    return bool(s.get("hand_edits.enabled", False)) if s is not None else False


def titles(db: DB, iid: str) -> list[str]:
    """The item's titles of hers and of ours before them (the ledger): a listing still showing one of them is ours —
    WO71's look, while an edit of ours brings her new title there."""
    entry = _ledger(db.item(iid)).get("title") or {}
    return [str(v) for v in [entry.get("value"), *(entry.get("was") or [])] if v]


def adopt(s, db: DB, row, found: dict, now: datetime | None = None, say: bool = True) -> dict:
    """Her values on `row`'s site made the item's own and brought to the other live sites (module doc)."""
    from thrift_agent import edits
    now = now or _now()
    iid, site = row["item_id"], row["marketplace"]
    it = db.item(iid)
    if it is None:
        return {}
    renders = loads(it["renders"]) or {}
    posh = dict(renders.get("poshmark") or {})
    ledger = _ledger(it)
    title, brand, desc = found.get("title"), found.get("brand"), found.get("description")
    # the values of ours being replaced, every site's: a site still showing one is no edit of hers
    for kind, value in found.items():
        was = [v for r in db.listings_for(iid) for v in ours(s, db, r)[kind]]
        entry = ledger.get(kind) or {}
        old = [v for v in dict.fromkeys([*(entry.get("was") or []), *was]) if not _same(kind, v, value)]
        ledger[kind] = {"value": value, "site": site, "at": _iso(now), "was": old[-WAS_MAX:]}
    others = [r for r in db.listings_for(iid) if r["marketplace"] != site and r["status"] == "posted" and r["url"]]
    names = [r["marketplace"] for r in others]
    made: list[str] = []
    # the edits first: each carries what its site shows NOW (its own hand edit is left as it is)
    if (title or desc) and names:
        descs = None
        if desc is not None:
            descs = {}
            for r in others:
                f = loads(r["fields_json"]) or {}
                if r["marketplace"] == "depop":
                    tags = [ln for ln in str(f.get("description") or "").split("\n") if ln.strip().startswith("#")]
                    descs["depop"] = "\n".join([title or depop_parts(f.get("description"))[0], "", desc, *(
                        ["", *tags] if tags else [])])
                else:
                    descs[r["marketplace"]] = desc
        made += edits.queue_text(db, iid, title=title, sites=names, descriptions=descs)
    looked_up = False
    if brand and names:
        # the brand of ours stays the NEXT name tried: a site whose list lacks hers keeps ours, never "Other" (live
        # 2026-11-27: Vinted's "RALPH Ralph Lauren" — Vinted had no "Lauren Ralph Lauren", the other sites do)
        old_brand = posh.get("brand")
        if old_brand and not posh.get("brand_label") and not _same("brand", old_brand, brand):
            posh["brand_label"] = old_brand
            renders["poshmark"] = posh
            db.set_item(iid, renders=renders)
        made += edits.queue_brand(s, db, iid, sites=[n for n in names if n != "poshmark"], brand=brand)
        if "poshmark" in names:
            # Poshmark: looked up on a NEW form first (brandcheck — none of the listing's three brand edits is spent on
            # a look); found → ONE brand edit
            from thrift_agent import brandcheck
            looked_up = brandcheck.add(db, iid, brand, now)
    # then the item's own: the render every relist posts from, every site's record
    if title:
        posh["title"] = title
    if brand:
        posh["brand"] = brand
    if desc is not None:
        posh["description"] = desc
    renders["poshmark"] = posh
    update = {"renders": renders, "hand_edits": json.dumps(ledger)}
    if title:
        update["owner_title"] = title
    if brand:
        update["owner_brand"] = brand
    db.set_item(iid, **update)
    for r in db.listings_for(iid):
        f = loads(r["fields_json"]) or {}
        if not f:
            continue
        mp = r["marketplace"]
        if title and mp in ("vinted", "ebay") and f.get("title") is not None:
            f["title"] = title
        if mp == "depop" and (title or desc is not None):
            first, rest = depop_parts(f.get("description"))
            tags = [ln for ln in str(f.get("description") or "").split("\n") if ln.strip().startswith("#")]
            body = desc if desc is not None else rest
            f["description"] = "\n".join([title or first, "", body, *(["", *tags] if tags else [])])
        elif desc is not None and mp != "poshmark" and "description" in f:
            f["description"] = desc
        if brand and mp != "poshmark":
            f.update(brand=brand, brand_typed=brand, brand_candidates=[brand, *[n for n in (
                f.get("brand_candidates") or []) if n != brand]])
        elif brand and mp == "poshmark" and "brand" in f:
            f["brand"] = brand
        db.upsert_listing(iid, mp, fields_json=f)
    back = _relist_again(db, iid, site) if title else []
    db.log(iid, "hand_edit_adopted", {"site": site, "found": found, "edits": made, "to": names, "relist_again": back,
                                      "poshmark_brand_looked_up": looked_up})
    if say:
        from thrift_agent import notify
        notify.say(line(db, iid, site, found, names, back, looked_up))
    return {"item": iid, "site": site, "found": found, "edits": made, "to": names, "relist_again": back,
            "poshmark_brand_looked_up": looked_up}


def retitle(db: DB, iid: str, title: str, now: datetime | None = None) -> bool:
    """A title of hers corrected by the operator (`thrift text --title` on an item whose title is hers — Alex,
    2026-11-27: her typo "lLauren" fixed, "the rest of her title stays as she wrote it"): the corrected one becomes the
    item's own — owner_title, the Poshmark render every relist posts from, every site's record, the ledger's value —
    and her earlier wording is kept with our values before (`was`): a site still showing it is an edit not landed yet,
    never a new edit of hers. The edits themselves are queued first (each carries what its site shows now). True when
    the item's title was hers."""
    it = db.item(iid)
    title = " ".join(str(title or "").split())
    if it is None or not it["owner_title"] or not title:
        return False
    ledger = _ledger(it)
    entry = ledger.get("title") or {}
    before = [*(entry.get("was") or []), entry.get("value"), it["owner_title"]]
    old = [v for v in dict.fromkeys(str(v) for v in before if v) if not _same("title", v, title)]
    ledger["title"] = {**entry, "value": title, "at": _iso(now or _now()), "was": old[-WAS_MAX:], "corrected": True}
    renders = loads(it["renders"]) or {}
    posh = dict(renders.get("poshmark") or {})
    posh["title"] = title
    renders["poshmark"] = posh
    db.set_item(iid, owner_title=title, renders=renders, hand_edits=json.dumps(ledger))
    for r in db.listings_for(iid):
        f = loads(r["fields_json"]) or {}
        if not f:
            continue
        if r["marketplace"] in ("vinted", "ebay") and f.get("title") is not None:
            f["title"] = title
        elif r["marketplace"] == "depop" and f.get("description"):
            _first, sep, rest = str(f["description"]).partition("\n")
            f["description"] = f"{title}{sep}{rest}"
        else:
            continue
        db.upsert_listing(iid, r["marketplace"], fields_json=f)
    db.log(iid, "hand_edit_corrected", {"title": title, "was": it["owner_title"]})
    return True


def _relist_again(db: DB, iid: str, site: str) -> list[str]:
    """WO71: the item's latest relist that left a listing as "not ours" for its title — her title — puts it back in
    line; a cycle already closed for it is opened again (live 2026-11-27: the silk pants' cycle closed at 9:55 PM with
    Poshmark "left" for her title)."""
    try:
        last = db.conn.execute("SELECT cycle, state FROM relist_cycles WHERE item_id=? ORDER BY cycle DESC LIMIT 1",
                               (iid,)).fetchone()
        if last is None or last["state"] not in ("running", "done"):
            return []
        rows = db.conn.execute("SELECT marketplace FROM relist_sites WHERE item_id=? AND cycle=? AND state='left' AND "
                               "why LIKE 'its title there is%'", (iid, last["cycle"])).fetchall()
    except Exception:  # noqa: BLE001 — no cycle tables (an old DB): nothing to put back
        return []
    out = [r["marketplace"] for r in rows]
    now = _iso(_now())
    for mp in out:
        db.conn.execute("UPDATE relist_sites SET state='due', why=NULL, updated_at=? WHERE item_id=? AND marketplace=? "
                        "AND cycle=? AND state='left'", (now, iid, mp, last["cycle"]))
    if out and last["state"] == "done":
        db.conn.execute("UPDATE relist_cycles SET state='running', done_at=NULL, updated_at=? WHERE item_id=? AND "
                        "cycle=?", (now, iid, last["cycle"]))
    db.conn.commit()
    return out


def line(db: DB, iid: str, site: str, found: dict, to: list[str], back: list[str], looked_up: bool = False) -> str:
    from thrift_agent import crosslist
    parts = []
    if found.get("title"):
        parts.append(f"title “{found['title']}”")
    if found.get("brand"):
        parts.append(f"brand {found['brand']}")
    if found.get("description") is not None:
        parts.append("her description")
    where = ", ".join(LABEL.get(m, m) for m in to)
    text = (f"✍️ {crosslist.item_name(db, iid)}: her own edit on {LABEL.get(site, site)} is now the item's — "
            f"{', '.join(parts)}. ")
    text += (f"Going to {where} (a site she changed herself is left as it is); " if to else "")
    text += "every relist keeps it."
    if looked_up:
        text += (f" Poshmark's brand: {found['brand']} is looked up in its list first (its brand edits are limited to "
                 "three) — changed once found.")
    if back:
        text += f" Its relist on {', '.join(LABEL.get(m, m) for m in back)} goes ahead with it."
    return text


# ---------------------------------------------------------------- the scan


def scan(s, db: DB, read_posh=None) -> list[dict]:
    """Every difference now (nothing changed): Poshmark's public page of each live listing (`read_posh`: one GET each,
    crosslist.poshmark_listing), Vinted's and Depop's shop lists as the poster's last bulk read kept them
    (<var>/shops/<site>.json)."""
    from thrift_agent import crosslist
    read_posh = read_posh or crosslist.poshmark_listing
    shops = {}
    for mp in ("vinted", "depop"):
        try:
            data = json.loads((s.path("db").parent / "shops" / f"{mp}.json").read_text(encoding="utf-8"))
            shops[mp] = {str(x.get("id")): x for x in data.get("listings") or []} | {
                str(x.get("slug")): x for x in data.get("listings") or [] if x.get("slug")}
        except (OSError, ValueError):
            shops[mp] = None
    out = []
    for row in db.conn.execute("SELECT * FROM listings WHERE status='posted' AND url IS NOT NULL AND marketplace IN "
                               "('poshmark', 'vinted', 'depop') ORDER BY item_id, marketplace").fetchall():
        mp = row["marketplace"]
        if mp == "poshmark":
            live = read_posh(row["url"]) or {}
            if not live or live.get("for_sale") is False:
                continue
            live = {k: live.get(k) for k in KINDS}
        else:
            shop = shops.get(mp)
            if not shop:
                continue
            key = str(row["listing_id"] or "")
            if mp == "depop" and not key:
                key = (re.search(r"/products/([^/?#]+)", str(row["url"])) or [None, ""])[1]
            rec = shop.get(key)
            if rec is None:
                continue
            live = {"title": rec.get("title"), "brand": rec.get("brand")} if mp == "vinted" else {
                "description": rec.get("description")}
        found = differences(s, db, row, live)
        if found:
            out.append({"item": row["item_id"], "site": mp, "found": found, "row": row})
    return out
