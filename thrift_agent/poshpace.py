"""WO74 §8 (the owner's decisions, 2026-12-11) — Poshmark's pace, and a restriction as one event.

Why (report 87, `reports/2026-12-10_87_wo74.md`): Poshmark restricted her account on Mon Dec 7 for one unshipped order.
Nothing showed the agent's own activity to be the reason, but it was machine-like — 354 changes in 39 days, 223 of them
in one 5-day burst, 44 edits in 5½ minutes, 70 deletes and reposts, ≥ 11,939 plain reads (~306 a day), the closet read
every 30 minutes day and night — and it took the restriction for 115 single "gone" listings while reading Poshmark for
two more days. A third restriction may be permanent.

§8 4, the budget (take-downs are never budgeted, never delayed):
- a CHANGE (a new listing, an edit of any kind, a price cut, a relist's Availability) only from 9 AM to 9 PM New York,
  a random 2–6 minutes after the last one (`may_change` / `changed`);
- edits (price, text, brand, photos, category, size, cover, availability) at most 10 a New York day;
- between two pages read, a random 10–40 s (poshread: Poshmark is read only through the poster's own Chrome — its
  defaults, nothing hidden — never by plain HTTP, never around a block);
- the closet at most every 2 hours, daytime only (reconcile.py); the photo check only the listings we changed, once a
  day, daytime (photocheck.py); the Poshmark form check weekly, daytime (formcheck.py); a brand-field edit one try,
  then the field is hers (edits.py).
§8 5: no delete-and-relist on Poshmark (relistcycle.py).
§8 6, a restriction is one event: the closet's own account status "restricted" — or no listing on it while we hold
  live ones — or the form's "account is restricted" banner → Poshmark paused at once (health: kind "account", page
  "restricted": no self-test, no 🚨, no group line), ONE private line, no read, no write, no form check, no take-down,
  no row recorded gone while it lasts; one closet look a day (or `thrift posh-look`) to see it lifted — then ONE
  private line, and nothing resumes by itself: the listings sold elsewhere come off Poshmark first, then
  `thrift posh-restore --apply`, then `thrift resume poshmark` (refused before both).

In the tests the budget is off unless a test asks for it (`@pytest.mark.posh_pace`, tests/conftest.py): the suite's
loops post one listing after another at any clock."""
from __future__ import annotations

import json
import random
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from thrift_agent.db import DB, loads

TZ = ZoneInfo("America/New_York")
HOURS = (9, 21)                     # changes from 9:00 AM to 9:00 PM New York
CHANGE_GAP = (120.0, 360.0)         # a random 2–6 minutes between two changes
PAGE_GAP = (10.0, 40.0)             # a random 10–40 s between two pages read
EDITS_A_DAY = 10                    # price / text / brand / photos / category / size / cover / availability edits
EDIT_KINDS = frozenset({"edit", "price", "text", "brand", "photos", "category", "size", "cover", "relist"})
CLOSET_EVERY = 2 * 3600             # the closet at most this often, daytime (≤ 6 a day)
LOOK_EVERY = 24 * 3600              # restricted: one look a day
FORMCHECK_EVERY = 7 * 24 * 3600     # the Poshmark form check: weekly
HELD_LISTINGS = 5                   # "no listing on the closet" means restricted only while we hold this many live
PACE = "posh_pace"                  # kv: {"next_at": epoch, "day": "YYYY-MM-DD", "edits": n, "changes": n, "last"}
RESTRICTED = "posh_restricted"      # kv: {"since", "how", "look_at", "lifted_at", "lifted_rows", "restored_at"}
LOOK_NOW = "posh_look_now"          # kv: a look asked for (`thrift posh-look`): its time
READS = "posh_reads"                # kv: {"day", "n", "by": {purpose: n}} — Poshmark pages read today (poshread)
REASON = "Poshmark restricted the account"


def now() -> datetime:
    return datetime.now(timezone.utc)


def on(s=None) -> bool:
    """The budget is on (settings `poshmark.pace.enabled`, true by default; the tests turn it off). Always the
    process's own settings (config.settings(): config/settings.yaml with the Mac's private and local layers) — a
    Settings object a caller built for itself never lifts it. `s` is accepted for the callers' convenience only."""
    try:
        from thrift_agent.config import settings
        return bool(settings().get("poshmark.pace.enabled", True))
    except Exception:  # noqa: BLE001 — a settings problem never lifts the budget
        return True


def local(t: datetime | None = None) -> datetime:
    return (t or now()).astimezone(TZ)


def in_hours(t: datetime | None = None) -> bool:
    h = local(t)
    return HOURS[0] <= h.hour < HOURS[1]


def _state(db: DB) -> dict:
    return loads(db.kv_get(PACE)) or {}


def _day(t: datetime) -> str:
    return local(t).date().isoformat()


def edits_today(db: DB, t: datetime | None = None) -> int:
    st = _state(db)
    return int(st.get("edits") or 0) if st.get("day") == _day(t or now()) else 0


def may_change(db: DB, kind: str, t: datetime | None = None, s=None) -> str | None:
    """None when a change of `kind` may start now on Poshmark, else why not ("restricted", "outside 9 AM – 9 PM",
    "the gap between two changes", "10 edits today"). Take-downs never ask."""
    if restricted(db):
        return "Poshmark restricted the account"
    if not on(s):
        return None
    t = t or now()
    if not in_hours(t):
        return "outside 9 AM – 9 PM"
    st = _state(db)
    if float(st.get("next_at") or 0) > t.timestamp():
        return "the gap between two changes"
    if kind in EDIT_KINDS and edits_today(db, t) >= EDITS_A_DAY:
        return f"{EDITS_A_DAY} edits today"
    return None


def changed(db: DB, kind: str, t: datetime | None = None, s=None, gap: float | None = None) -> None:
    """A change of `kind` was made (or tried) on Poshmark: the next one waits a random 2–6 minutes; an edit counts
    toward the day's 10."""
    t = t or now()
    st = _state(db)
    day = _day(t)
    if st.get("day") != day:
        st = {"day": day, "edits": 0, "changes": 0}
    st["changes"] = int(st.get("changes") or 0) + 1
    if kind in EDIT_KINDS:
        st["edits"] = int(st.get("edits") or 0) + 1
    wait = gap if gap is not None else (random.uniform(*CHANGE_GAP) if on(s) else 0.0)
    st["next_at"] = t.timestamp() + wait
    st["last"] = {"kind": kind, "at": t.isoformat(timespec="seconds")}
    db.kv_set(PACE, json.dumps(st))


def page_gap(s=None) -> float:
    """The pause between two pages read (poshread): a random 10–40 s; none while the budget is off (the tests)."""
    return random.uniform(*PAGE_GAP) if on(s) else 0.0


def note_read(db: DB, purpose: str, t: datetime | None = None) -> None:
    """One Poshmark page read (poshread), counted for the day — the evidence of the pace."""
    t = t or now()
    st = loads(db.kv_get(READS)) or {}
    if st.get("day") != _day(t):
        st = {"day": _day(t), "n": 0, "by": {}}
    st["n"] = int(st.get("n") or 0) + 1
    st["by"][purpose] = int(st["by"].get(purpose) or 0) + 1
    db.kv_set(READS, json.dumps(st))


# ---------------------------------------------------------------- §8 6: a restriction is one event

def restricted(db: DB) -> dict | None:
    """The restriction while it lasts (until `thrift resume poshmark` ends it), else None."""
    st = loads(db.kv_get(RESTRICTED))
    return st if isinstance(st, dict) and st.get("since") else None


def _clock(t: datetime) -> str:
    h = local(t)
    return f"{h.strftime('%a %b')} {h.day}, {h.hour % 12 or 12}:{h.minute:02d} {'AM' if h.hour < 12 else 'PM'}"


def note_restricted(db: DB, how: str, t: datetime | None = None) -> bool:
    """Poshmark restricted the account (`how`: what showed it): Poshmark paused at once — no read, no write, no form
    check, no take-down — and ONE private line. True when it is new."""
    from thrift_agent import health, notify
    t = t or now()
    if restricted(db):
        return False
    db.kv_set(RESTRICTED, json.dumps({"since": t.isoformat(timespec="seconds"), "how": how}))
    health.pause(db, "poshmark", f"{REASON} ({how})", "account", page="restricted", say=False, at=t)
    db.log(None, "posh_restricted", {"how": how})
    notify.say(f"⛔ Poshmark restricted the account (seen {_clock(t)}: {how}) — her email has the reason. Nothing on "
               "Poshmark until it is lifted: no listing, edit, take-down or read; one look a day to see it lifted.")
    return True


SEEDED = "posh_wo74_seeded"          # kv: the one-time seed below ran
WO74_SINCE = "2026-12-08T00:31:20+00:00"     # Poshmark's email "Account restricted for 3 days" (Mon Dec 7, 7:31 PM NY)
WO74_TRACE = 20                      # this many Poshmark rows recorded "gone" since then: the restriction's trace


def seed(db: DB) -> bool:
    """Once (the Poshmark worker's first start with this code): the restriction of Mon Dec 7, 2026 happened before a
    restriction could be recorded — its trace is the Poshmark rows the photo check recorded "gone from Poshmark" after
    it began (112 by Dec 10). With that trace, the restriction is recorded as open: the first daily look decides
    whether it is lifted, and nothing else happens on Poshmark until `thrift posh-restore --apply` and `thrift resume
    poshmark` (the owner's order, WO74 §9 / §10). True when it seeded."""
    if db.kv_get(SEEDED):
        return False
    db.kv_set(SEEDED, now().isoformat(timespec="seconds"))
    if restricted(db):
        return False
    n = db.conn.execute("SELECT COUNT(*) FROM listings WHERE marketplace='poshmark' AND status='delisted' AND "
                        "updated_at >= ? AND LOWER(COALESCE(error, '')) LIKE 'gone from poshmark%'",
                        (WO74_SINCE,)).fetchone()[0]
    if n < WO74_TRACE:
        return False
    return note_restricted(db, f"Poshmark's email 'Account restricted for 3 days' of Mon Dec 7, 7:31 PM — {n} of its "
                               "listings recorded gone since; not yet seen lifted",
                           datetime.fromisoformat(WO74_SINCE))


def judge(closet: dict, held: int) -> str | None:
    """What a closet read says of the account: "restricted" (its own status, or no listing while we hold `held` ≥
    HELD_LISTINGS live), "ok" (listings shown, not restricted), or None (not read)."""
    if not closet.get("read"):
        return None
    if str(closet.get("account") or "").lower() == "restricted":
        return "restricted"
    if not closet.get("rows"):
        return "restricted" if held >= HELD_LISTINGS else None
    return "ok"


def held_live(db: DB) -> int:
    return int(db.conn.execute("SELECT COUNT(*) FROM listings WHERE marketplace='poshmark' AND status='posted'"
                               ).fetchone()[0])


def look_due(db: DB, t: datetime | None = None, s=None) -> bool:
    """Restricted: a look at the closet is due — asked for (`thrift posh-look`), or once a day in the daytime."""
    st = restricted(db)
    if not st:
        return False
    t = t or now()
    if db.kv_get(LOOK_NOW):
        return True
    if not in_hours(t):
        return False
    last = st.get("look_at")
    last_t = datetime.fromisoformat(last) if last else datetime.fromisoformat(st["since"])
    return (t - last_t).total_seconds() >= LOOK_EVERY


def note_look(db: DB, closet: dict, t: datetime | None = None) -> str:
    """A look while restricted: "lifted" (ONE private line; nothing resumes), "still", or "unread"."""
    from thrift_agent import notify
    t = t or now()
    st = restricted(db) or {}
    db.kv_set(LOOK_NOW, "")
    st["look_at"] = t.isoformat(timespec="seconds")
    verdict = judge(closet, held=0)
    if verdict == "ok" and not st.get("lifted_at"):
        st["lifted_at"] = st["look_at"]
        st["lifted_rows"] = len(closet.get("rows") or [])
        db.kv_set(RESTRICTED, json.dumps(st))
        db.log(None, "posh_lifted", {"rows": st["lifted_rows"]})
        notify.say(f"✅ Poshmark shows her closet again ({st['lifted_rows']} listings on its first page) — the "
                   "restriction looks lifted. Nothing resumes by itself. Next: the listings sold elsewhere come off "
                   "Poshmark first (the evening list names them), then `thrift posh-restore --apply`, then "
                   "`thrift resume poshmark`.")
        return "lifted"
    db.kv_set(RESTRICTED, json.dumps(st))
    db.log(None, "posh_look", {"verdict": verdict or "unread"})
    return "unread" if verdict is None else "still" if verdict == "restricted" else "lifted"


def note_restored(db: DB, t: datetime | None = None) -> None:
    """`thrift posh-restore --apply` ran after the lift (resume's second condition)."""
    st = restricted(db)
    if st:
        st["restored_at"] = (t or now()).isoformat(timespec="seconds")
        db.kv_set(RESTRICTED, json.dumps(st))


def resume_refused(db: DB) -> str | None:
    """Why `thrift resume poshmark` is refused now (the owner's order: lifted, then posh-restore), else None."""
    st = restricted(db)
    if not st:
        return None
    if not st.get("lifted_at"):
        return ("Poshmark still reads as restricted (no look has seen her closet back). `thrift posh-look` asks for "
                "one now; `--force` resumes anyway.")
    if not st.get("restored_at"):
        return ("run `thrift posh-restore --apply` first (the rows the restriction made 'gone' put right), after the "
                "listings sold elsewhere are off Poshmark; `--force` resumes anyway.")
    return None


def end(db: DB) -> None:
    """The restriction is over (the owner's `thrift resume poshmark`)."""
    st = restricted(db)
    if st:
        db.log(None, "posh_restriction_ended", {"since": st.get("since"), "lifted_at": st.get("lifted_at")})
    db.kv_set(RESTRICTED, "")


def formcheck_due(db: DB, last_started: str | None, t: datetime | None = None, s=None) -> bool:
    """The Poshmark form check: weekly and in the daytime (§8 4) — never while restricted."""
    if restricted(db):
        return False
    if not on(s):
        return True
    t = t or now()
    if not in_hours(t):
        return False
    if not last_started:
        return True
    try:
        last = datetime.fromisoformat(last_started)
    except ValueError:
        return True
    return (t - last).total_seconds() >= FORMCHECK_EVERY


def closet_due(db: DB, last: float, t: datetime | None = None, s=None) -> bool:
    """The closet read (reconcile.py): never while restricted (the look is `look_due`'s); with the budget, at most
    every 2 hours in the daytime."""
    if restricted(db):
        return False
    t = t or now()
    if not on(s):
        from thrift_agent import reconcile
        return t.timestamp() - last >= reconcile.EVERY_S
    return in_hours(t) and t.timestamp() - last >= CLOSET_EVERY


def since_day(st: dict | None) -> datetime | None:
    try:
        return datetime.fromisoformat(st["since"]) if st and st.get("since") else None
    except (KeyError, ValueError):
        return None


def summary(db: DB) -> str | None:
    """One line for `thrift doctor` / status: the restriction, or today's pace."""
    st = restricted(db)
    if st:
        since = since_day(st)
        return (f"⛔ Poshmark restricted since {_clock(since) if since else st['since']}"
                + (f" — looks lifted ({st['lifted_at'][:16]})" if st.get("lifted_at") else ""))
    reads = loads(db.kv_get(READS)) or {}
    t = now()
    return (f"Poshmark pace today: {edits_today(db, t)} of {EDITS_A_DAY} edits, "
            f"{int(_state(db).get('changes') or 0) if _state(db).get('day') == _day(t) else 0} changes, "
            f"{int(reads.get('n') or 0) if reads.get('day') == _day(t) else 0} pages read")
