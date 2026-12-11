"""WO74 7c — the trademark guard's newer names on listings that are live already (the owner, 2026-12-11: "remove
'Belle-inspired' and add the Disney princess names to the trademark guard"; live: i_261101_148e26, an unlicensed
Relibeauty costume — "Belle" in its title and "Belle-inspired princess costume dress" in its description on Depop, Vinted
and eBay, and on Poshmark, hidden by the restriction).

What goes up from now passes the guard by itself (brands.guard in pipeline.guard_marks, runner._guard_render,
crosslist.strict_title — a relist too). What is live already is put right here, by the edits every text change uses:
ONE text edit per live site, only where the guard changes that site's text (edits.queue_text — the running poster
makes it: the edit page, read back, saved once; it carries what the site shows now, so a listing she changed by hand
is left as it is), never her own title (items.owner_title) nor her own description (a hand edit of hers taken —
items.hand_edits — or an import whose text she kept). The records follow when each edit lands (edits._mirror).

A command, not a repair at the worker's start: Poshmark's rows are 'delisted' while the restriction lasts and come
back 'posted' only with `thrift posh-restore --apply` (WO74 §9) — a start-time repair would have run before that and
missed the Poshmark listing, the one Poshmark's rules are about — and after the reinstatement the owner's slow ramp
decides when Poshmark gets an edit. `thrift marks --scan [--item <id>]` lists them (nothing changed); `thrift marks
--apply [--item <id>] [--dry-run]` queues the edits (run it again after `thrift posh-restore --apply`)."""
from __future__ import annotations

from thrift_agent import brands, edits
from thrift_agent.db import DB, loads

SITES = ("poshmark", "depop", "vinted", "ebay")


def ok_text(facts: dict) -> str:
    """Where a mark may stand because the item's own label says it (as runner._guard_render reads it): its style name,
    a collab or a premium line its labels show."""
    prem = facts.get("premium") or {}
    vals = [(facts.get("style_name") or {}).get("value"), (prem.get("collab") or {}).get("value"),
            (prem.get("line") or {}).get("value")]
    return " · ".join(str(x) for x in vals if x)


def hers(it) -> tuple[bool, bool]:
    """(her title, her description): never touched here. Her title: items.owner_title (her `thrift edit --title`, a
    hand edit of hers taken, an import whose text she kept). Her description: a hand edit of hers taken (the ledger's
    description names the site she made it on), or an import whose text she kept (its owner_title is set)."""
    keys = it.keys()
    ledger = (loads(it["hand_edits"]) or {}) if "hand_edits" in keys and it["hand_edits"] else {}
    title = bool(it["owner_title"])
    desc = bool((ledger.get("description") or {}).get("site")) or bool(
        "import_of" in keys and it["import_of"] and it["owner_title"])
    return title, desc


def _guarded(text, own: list[str], ok: str, context: str = "") -> tuple[str | None, list[str]]:
    if not text:
        return text, []
    new, found = brands.guard(text, own, ok, context)
    return (new, found) if new != text else (text, [])


def plan_item(s, db: DB, it) -> list[dict]:
    """The item's live sites whose text the guard changes now: one entry a site — {"item", "site", "title": (old, new)
    or None, "description": (old, new) or None, "marks"}."""
    facts = loads(it["facts"]) or {}
    posh = (loads(it["renders"]) or {}).get("poshmark") or {}
    fb = facts.get("brand") if isinstance(facts.get("brand"), dict) else {}
    owner = it["owner_brand"] if "owner_brand" in it.keys() else None
    aliases = brands.for_settings(s) if s is not None else None
    own = brands.own_names(posh.get("brand") or fb.get("value"), fb.get("value"), owner, aliases)
    ok = ok_text(facts)
    her_title, her_desc = hers(it)
    out = []
    for row in db.listings_for(it["id"]):
        site = row["marketplace"]
        if site not in SITES or row["status"] != "posted" or not row["url"]:
            continue
        fields = loads(row["fields_json"]) or {}
        marks: list[str] = []
        if site == "depop":                    # its title is its description's first line; the hashtags close it
            whole = str(fields.get("description") or "")
            first, sep, rest = whole.partition("\n")
            new_first, m1 = (first, []) if her_title else _guarded(first, own, ok)
            # the rest read with its first line around it, as the guard reads Depop's whole text (strict_title)
            new_rest, m2 = (rest, []) if her_desc else _guarded(rest, own, ok, context=first)
            marks = [*m1, *m2]
            title = (first, new_first) if new_first != first else None
            new_whole = f"{new_first}{sep}{new_rest}"
            desc = (whole, new_whole) if new_whole != whole else None
        else:
            old_t, old_d = (posh.get("title"), posh.get("description")) if site == "poshmark" else \
                (fields.get("title"), fields.get("description"))
            new_t, m1 = (old_t, []) if her_title else _guarded(old_t, own, ok)     # each on its own, as a new
            new_d, m2 = (old_d, []) if her_desc else _guarded(old_d, own, ok)      # listing's guard reads them
            marks = [*m1, *m2]
            title = (old_t, new_t) if new_t != old_t else None
            desc = (old_d, new_d) if new_d != old_d else None
        if title or desc:
            out.append({"item": it["id"], "site": site, "title": title, "description": desc,
                        "marks": sorted(set(marks), key=str.lower)})
    return out


def plan(s, db: DB, item: str | None = None) -> list[dict]:
    """Every live listing whose title / description the guard changes now (nothing changed): its item, site, old and
    new texts, the marks. Test items never."""
    sql = "SELECT DISTINCT item_id FROM listings WHERE status='posted' AND url IS NOT NULL"
    rows = db.conn.execute(sql + (" AND item_id=?" if item else "") + " ORDER BY item_id", (item,) if item else ())
    out = []
    for r in rows.fetchall():
        it = db.item(r["item_id"])
        if it is None or ("test" in it.keys() and it["test"]):
            continue
        out += plan_item(s, db, it)
    return out


def apply(s, db: DB, item: str | None = None, dry: bool = False) -> list[dict]:
    """The plan's edits queued: ONE text edit per site (a site with a text edit already in flight gets none —
    edits.queue). Returns the plan's entries, each with the rows made ("rows")."""
    out = []
    for entry in plan(s, db, item):
        site, iid = entry["site"], entry["item"]
        new_title = entry["title"][1] if entry["title"] else None          # Depop: its new first line
        descs = {site: entry["description"][1]} if entry["description"] else None    # Depop: its whole new text
        rows = edits.queue_text(db, iid, title=new_title, sites=[site], descriptions=descs, dry=dry)
        db.log(iid, "marks_edit_queued", {"site": site, "marks": entry["marks"], "rows": rows, "dry": dry})
        out.append({**entry, "rows": rows})
    return out


def line(entry: dict) -> str:
    """One line for the terminal: "i_… · Depop — Belle: title “…” → “…”; the description"."""
    what = []
    if entry["title"]:
        what.append(f"title “{entry['title'][0]}” → “{entry['title'][1]}”")
    if entry["description"]:
        what.append("the description")
    label = {"poshmark": "Poshmark", "depop": "Depop", "vinted": "Vinted", "ebay": "eBay"}.get(entry["site"],
                                                                                              entry["site"])
    return f"{entry['item']} · {label} — {', '.join(entry['marks']) or 'marks'}: {'; '.join(what)}"
