"""WO56 (the owner, 2026-11-09 8:34 PM: "give me a WO so I can pass captcha or whatever is needed by human"): human steps
in one minute. Since WO54 only four things wait for a person — the price, a size no photo shows, a password or sign-in
code, a real CAPTCHA — and WO54 §4 hid the agent's browser (the Thrift Chrome opens only for work, quits after 10 idle
minutes, its tidy closes every page no job holds), a 🚨 "Vinted shows a CAPTCHA" pointed to a window nobody could find.
The owner does the step from a PC or phone on the Mac's screen (Remote Management / VNC over Tailscale).

What a human step is (`kind_of`): a sign-in that needs a password ("login"); a one-time code or the site's own "confirm
it's you" ("verify"); a real CAPTCHA ("captcha"); a "verify you are human" page that does not clear by itself within 2
minutes, on two loads 15 minutes apart ("challenge" — the first is waited out quietly: `quiet_challenge`). A block page
("turned the Mac away") is none: nobody can type or click it away — it passes by itself (its self-test and the 20-minute
🚨, as before WO56). The agent never solves a CAPTCHA, never uses a solving service, never types a password.

- begin: the site paused as an account pause (crosslist.block → health: every other site and item keeps posting), its
  page HELD — the bridge tells the extension (`for_bridge`): the tab in a window of its own titled "<Site> — human step",
  never tidied, the Thrift Chrome never quit while a step is pending — and ONE private message with the screenshot. No
  group line, no 🚨 (WO54 §2's account alarm and the group's plain line are replaced by it).
- "show" in the private chat: that window to the front on the Mac (only then, only that one), back to hidden after 5
  minutes or when it clears; "later": no reminder for 12 h; "done": looked at again now (accepted, never needed).
- clear: the extension reads the held page every 10 seconds (`seen`); a page that is no stop page any more → ONE
  "✅ <Site> back — posting resumed", the site resumed (health.resume), the item goes on. A step whose page is gone (the
  Chrome quit for the quiet hours, a tab closed) is looked at again by the site's own self-test.
- reminders: every 12 h while pending and once at 2:05 PM after the quiet hours (they still win: at 8:30 everything
  stops, the step waits for 2:00 PM unless she says "post now"); never more.
- the record: event `human_step` {site, kind, page, at, cleared_at, seconds, person_needed} for every step — a security
  check that passed by itself too (person_needed false) — kv `human_step_log` (the last 30), and `thrift doctor`.

kv `human_steps` (written by the poster): {site: {"kind", "page", "since", "reason", "said": [iso…], "snooze", "shown",
"done", "seen", "seen_page", "seen_url", "good", "shot"}}; kv `human_step_asks` (the worker's replies, taken by the
poster): {site: {"later" | "done": iso}}; kv `human_challenge` {site: iso}: a first "Just a moment" waited out.

WO69 (live 2026-11-25/26: Poshmark and Vinted waited 17 hours for a sign-in; the owner looked at the Mac at 10:38 AM and
found no window — by design nothing was on the screen until "show", and in the quiet hours nothing could be): "show"
(typed, or the [Show on the Mac] button on the step's message and every reminder) is ONE request for every pending
site (kv `human_step_show`): each site's own browser puts a usable sign-in window in front, full size (two sites side
by side), titled "<Site> — sign in here" — its held page, else the site's sign-in page opened fresh — and reports what
it shows (kv `human_step_shown:<site>`: in front or not, its picture); ONE reply then says what is really on the Mac's
screen, with a picture (`confirm_show`), or plainly why not (the quiet hours, the lid closed, the poster not running,
a window that didn't come up). In the quiet hours "show" is answered by the quiet tick (quietctl.peek): "signin now"
opens just the sign-in windows (quiet.signin: nothing else runs) and the quiet hours close again once they clear. The
messages say that nothing is on the screen until Show, name every site waiting and what each holds up (`held_up`);
after the sign-in the site's backlog goes first-things-first (take-downs, then listings and drops) and ONE line says
when it is done (`backlog_tick`)."""
from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from thrift_agent import notify
from thrift_agent.db import DB, loads

KEY = "human_steps"
ASKS = "human_step_asks"
CHALLENGED = "human_challenge"
LOG = "human_step_log"
LOG_MAX = 30
HUMAN = ("login", "captcha", "verify", "challenge")          # the pages only a person settles (a block passes by itself)
STOPS = ("login", "captcha", "verify", "challenge", "block")  # a held page that still shows one of these: not cleared
GOOD = ("form", "listing", "landing")                       # a page that is plainly the site's own again: cleared at once
EXTENSION_SITES = ("depop", "vinted")                        # their steps are held in the Thrift Chrome (the bridge)
REMIND_EVERY = timedelta(hours=12)
AFTER_QUIET = timedelta(minutes=5)       # the reminder after the quiet hours: at 2:05 PM
SNOOZE = timedelta(hours=12)             # "later"
SHOW_FOR = 900.0                         # "show": the window in front this long at most (seconds), then hidden again
#                                          (WO69: 15 min — a code by email takes a while; kept longer while she uses it)
SHOW_REQ = "human_step_show"             # WO69 kv: the owner's last "show" {"id", "at", "sites", "reply_to", ...}
SHOWN = "human_step_shown:"              # ... per site: what its window shows {"req", "ok", "focused", "shot", ...}
TAKEN = "human_step_taken:"              # ... per site: the request its browser took {"req", "at"}
BACKLOG = "human_step_backlog"           # ... per site: the backlog after a sign-in {"cleared_at", "held", ...}
CONFIRM_WAIT = 90.0                      # s after a site's browser took the show: answered with what came by then
FALLBACK_AFTER = 150.0                   # s after the ask with no answer at all: the worker answers itself
LATE_ASK = timedelta(minutes=5)          # an ask older than this when taken: "the Mac was asleep when you asked"
BACKLOG_GIVE_UP = timedelta(hours=24)    # the backlog line says what still waits after this long
ORDER = ("poshmark", "vinted", "depop")  # left to right on the screen, two sites side by side
BUTTONS = [[{"text": "🖥 Show on the Mac", "callback_data": "hs:show"}, {"text": "Later", "callback_data": "hs:later"}]]
SIGNIN_BUTTONS = [[{"text": "🔑 Sign in now", "callback_data": "hs:signin"}]]
NOTHING = "Nothing waits for a person on the Mac now — every site posts by itself."
CHALLENGE_RETRY = 15 * 60                # a first "Just a moment" still there after 2 min: tried again this long after
CHALLENGE_WITHIN = timedelta(hours=2)    # ... a second one within this is the human step
WATCH_FRESH = 45.0                       # the extension read the held page this recently (s): watched, no self-test
STALE_AFTER = 120.0                      # ... no reading this long: its page is opened again by the self-test (once)
DEFAULT_ADDRESS = "100.109.116.57"       # the Mac's Tailscale address (settings human_steps.vnc_address)
LABEL = {"poshmark": "Poshmark", "depop": "Depop", "vinted": "Vinted", "ebay": "eBay"}
WHAT = {"captcha": "a CAPTCHA", "verify": "a check that it's you (a code or a confirmation)",
        "challenge": "a “verify you are human” check that didn't pass by itself", "login": "a sign-in"}
DO = {"captcha": "solve it", "verify": "do the check (any code is typed by you)",
      "challenge": "do the check (tick its box)", "login": "sign in"}
WORDS = {"show": "show", "later": "later", "done": "done"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(t: datetime) -> str:
    return t.isoformat(timespec="seconds")


def _when(v) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _clock(t: datetime) -> str:
    return t.astimezone().strftime("%I:%M %p").lstrip("0")


def _all(db: DB) -> dict:
    return loads(db.kv_get(KEY)) or {}


def _save(db: DB, data: dict) -> None:
    db.kv_set(KEY, json.dumps(data))


def address(s=None) -> str:
    """The Mac's address for Screen Sharing (settings human_steps.vnc_address)."""
    try:
        if s is None:
            from thrift_agent.config import settings
            s = settings()
        return str(s.get("human_steps.vnc_address") or DEFAULT_ADDRESS).strip() or DEFAULT_ADDRESS
    except Exception:  # noqa: BLE001 — the message never fails for its address
        return DEFAULT_ADDRESS


# ---------------------------------------------------------------- what a human step is

def kind_of(page: str | None, reason: str = "") -> str | None:
    """"login" | "captcha" | "verify" | "challenge" for a page only a person settles, else None (a block page, a
    restricted account, anything else). `page`: the poster's word for what the site showed; without one (Poshmark's
    own poster), read from the reason."""
    if page in HUMAN:
        return page
    if page:
        return None
    low = (reason or "").lower()
    if "restricted" in low or "403" in low or "turned" in low or "block" in low:
        return None
    if "captcha" in low:
        return "captcha"
    if re.search(r"not logged in|logged out|log ?in|sign ?in", low):
        return "login"
    if re.search(r"verif|confirm it", low):
        return "verify"
    return None


def pending(db: DB, site: str | None = None) -> dict:
    """The pending human steps ({site: record}), or one site's record ({} when none)."""
    data = _all(db)
    return (data.get(site) or {}) if site is not None else data


def watching(db: DB, site: str, at: datetime | None = None) -> bool:
    """The step's page is held and the extension read it within WATCH_FRESH seconds, still a stop page: the 10-second
    check decides when it clears (the site's self-test waits)."""
    rec = pending(db, site)
    seen = _when(rec.get("seen")) if rec else None
    if seen is None:
        return False
    return ((at or _now()) - seen).total_seconds() < WATCH_FRESH and rec.get("seen_page") in STOPS


def _others(db: DB, site: str, s=None) -> list[str]:
    """The other sites that are on and not paused: "Depop and Poshmark keep posting meanwhile"."""
    from thrift_agent import health
    try:
        if s is None:
            from thrift_agent.config import settings
            s = settings()
        on = [mp for mp in ("depop", "vinted") if s.get(f"marketplaces.{mp}.enabled", False)] + \
            (["poshmark"] if s.get("marketplaces.poshmark.enabled", True) is not False else [])
    except Exception:  # noqa: BLE001 — the message never fails for this
        on = ["depop", "vinted", "poshmark"]
    return [LABEL[mp] for mp in on if mp != site and not health.state(db, mp)]


def _keep_posting(others: list[str]) -> str:
    if not others:
        return ""
    names = " and ".join(others) if len(others) <= 2 else ", ".join(others[:-1]) + f" and {others[-1]}"
    return f" {names} keep{'s' if len(others) == 1 else ''} posting meanwhile."


def _names(sites) -> str:
    names = [LABEL.get(x, x) for x in sites]
    return " and ".join(names) if len(names) <= 2 else ", ".join(names[:-1]) + f" and {names[-1]}"


def title(site: str, kind: str | None = None) -> str:
    """WO69: the step window's title on the Mac: "Vinted — sign in here" (a CAPTCHA or a check: "… — do the check
    here")."""
    return f"{LABEL.get(site, site)} — {'sign in here' if kind in (None, 'login', 'verify') else 'do the check here'}"


NO_WAIT = " Nothing is on the Mac's screen until you tap Show."


def held_up(db: DB, site: str) -> dict:
    """WO69: what a paused site holds up now — items waiting to post there, take-downs (a sale elsewhere: the item
    could sell twice), price drops due. Never raises (a count that can't be made is 0)."""
    from thrift_agent import health, pricedrop, sales
    out = {"items": 0, "takedowns": 0, "drops": 0}
    for key, count in (("items", lambda: health.waiting(db, site)),
                       ("takedowns", lambda: len(sales.pending(db, site))),
                       ("drops", lambda: len([r for r in pricedrop.due_rows(db, site)
                                              if not ("dry" in r.keys() and r["dry"])]))):
        try:
            out[key] = int(count() or 0)
        except Exception:  # noqa: BLE001 — the message never fails for a count
            out[key] = 0
    return out


def held_text(counts: dict) -> str:
    """"1 take-down, 3 items waiting to post, 2 price drops" (take-downs first: they matter most), "" for none."""
    parts = []
    if n := counts.get("takedowns"):
        parts.append(f"{n} take-down{'s' if n != 1 else ''} (sold elsewhere — still for sale there)")
    if n := counts.get("items"):
        parts.append(f"{n} item{'s' if n != 1 else ''} waiting to post")
    if n := counts.get("drops"):
        parts.append(f"{n} price drop{'s' if n != 1 else ''}")
    return ", ".join(parts)


def _held_line(db: DB, sites) -> str:
    """" Held up: Poshmark — 3 items waiting to post; Vinted — 1 take-down." ("" when nothing is held up)."""
    per = [(mp, held_text(held_up(db, mp))) for mp in sites]
    per = [(mp, t) for mp, t in per if t]
    if not per:
        return ""
    if len(sites) == 1:
        return f" Held up there: {per[0][1]}."
    return " Held up: " + "; ".join(f"{LABEL.get(mp, mp)} — {t}" for mp, t in per) + "."


def message(site: str, kind: str, at: datetime, others: list[str], addr: str, shot: bool = True, held: str = "",
            also: str = "") -> str:
    """The one private message: what the site wants, that nothing is on the screen until Show (WO69), what it holds
    up, what to do in one minute, and that the rest goes on."""
    label = LABEL.get(site, site)
    pic = " (screenshot)" if shot else ""
    keep = _keep_posting(others)
    if kind == "login":
        return (f"🔐 {label} wants you to sign in{pic}, since {_clock(at)}.{NO_WAIT}{held}{also} Connect to the Mac's "
                f"screen (Screen Sharing, {addr}), tap Show (or reply show) and type the password or code yourself on "
                f"the Mac's screen — the agent never types it.{keep}")
    return (f"🔐 {label} wants a person — {WHAT.get(kind, 'a check')}{pic}, since {_clock(at)}.{NO_WAIT}{held}{also} "
            f"1 minute: connect to the Mac's screen (Screen Sharing, {addr}), tap Show (or reply show), "
            f"{DO.get(kind, 'do it')} in the window that comes up, and that's it.{keep}")


def _what(rec: dict) -> str:
    return "a sign-in" if rec.get("kind") == "login" else WHAT.get(rec.get("kind"), "a check")


def reminder(site: str, rec: dict, at: datetime, addr: str, held: str = "") -> str:
    label = LABEL.get(site, site)
    since = _when(rec.get("since")) or at
    return (f"🔐 Reminder ({_clock(at)}): {label} still wants a person — {_what(rec)}, since {_clock(since)}."
            f"{NO_WAIT}{held} Connect to the Mac's screen (Screen Sharing, {addr}) and tap Show (or reply show) — or "
            f"Later: no reminder for 12 hours.")


def reminder_all(recs: dict, at: datetime, addr: str, held: str = "") -> str:
    """WO69: ONE reminder naming every site waiting (Show opens them all)."""
    if len(recs) == 1:
        (site, rec), = recs.items()
        return reminder(site, rec, at, addr, held)
    each = " · ".join(f"{LABEL.get(mp, mp)}: {_what(rec)} since {_clock(_when(rec.get('since')) or at)}"
                      for mp, rec in sorted(recs.items(), key=lambda kv: _order(kv[0])))
    return (f"🔐 Reminder ({_clock(at)}): {_names(sorted(recs, key=_order))} still want a person — {each}.{NO_WAIT}"
            f"{held} Connect to the Mac's screen (Screen Sharing, {addr}) and tap Show (or reply show) — it opens "
            f"them all — or Later: no reminder for 12 hours.")


def _order(site: str) -> int:
    return ORDER.index(site) if site in ORDER else len(ORDER)


# ---------------------------------------------------------------- a step begins

def quiet_challenge(db: DB, site: str, reason: str, page: str | None, at: datetime | None = None) -> bool:
    """WO56 §1: a "Just a moment… verifying you are human" page that did not pass by itself in 2 minutes (the page waits
    it out: ext/content/common.js). The FIRST is no human step — the site paused quietly (no line, no picture), tried
    again CHALLENGE_RETRY later by its self-test. There again within CHALLENGE_WITHIN: False — the caller makes it a
    human step. True when it was the quiet first one."""
    if page != "challenge" or pending(db, site):
        return False
    from thrift_agent import health
    t = at or _now()
    seen = loads(db.kv_get(CHALLENGED)) or {}
    first = _when(seen.get(site))
    if first is not None and t - first < CHALLENGE_WITHIN:
        seen.pop(site, None)
        db.kv_set(CHALLENGED, json.dumps(seen))
        return False
    seen[site] = _iso(t)
    db.kv_set(CHALLENGED, json.dumps(seen))
    health.pause(db, site, reason, "account", error=reason, page="challenge", say=False, wait=CHALLENGE_RETRY, at=t)
    db.log(None, "human_challenge", {"site": site, "at": _iso(t),
                                     "retry_at": _iso(t + timedelta(seconds=CHALLENGE_RETRY))})
    return True


def begin(db: DB, site: str, page: str | None, reason: str = "", shot=None, at: datetime | None = None,
          s=None) -> bool:
    """A human step on `site` (its pause is health's, made by the caller): recorded and said ONCE, in the private chat,
    with the page's screenshot. A step pending already keeps its record (the newer page is the held one; never a
    second message). True when the message went now."""
    kind = kind_of(page, reason)
    if kind is None:
        return False
    t = at or _now()
    data = _all(db)
    cur = data.get(site)
    if cur:
        cur.update(page=page or cur.get("page"), reason=(reason or cur.get("reason") or "")[:300], again=_iso(t),
                   good=0)
        if kind != cur.get("kind"):
            cur["kinds"] = sorted({*(cur.get("kinds") or [cur.get("kind")]), kind})
        data[site] = cur
        _save(db, data)
        db.log(None, "human_step_again", {"site": site, "kind": kind, "page": page})
        return False
    shown_shot = bool(shot) and Path(str(shot)).is_file()
    data[site] = {"kind": kind, "page": page or kind, "since": _iso(t), "reason": (reason or "")[:300],
                  "said": [_iso(t)], "snooze": None, "shown": None, "done": None, "seen": None, "seen_page": None,
                  "seen_url": None, "good": 0, "shot": str(shot) if shown_shot else None}
    _save(db, data)
    db.log(None, "human_step_pending", {"site": site, "kind": kind, "page": page, "at": _iso(t),
                                        "reason": (reason or "")[:200]})
    waiting = sorted((mp for mp in data if mp != site), key=_order)       # WO69: every site waiting, named
    also = (f" {_names(waiting)} wait{'s' if len(waiting) == 1 else ''} for a person too — Show opens "
            f"{'both' if len(waiting) == 1 else 'them all'}." if waiting else "")
    also += chrome_cause(t)                                    # WO69 §2.6: an update just before names itself
    text = message(site, kind, t, _others(db, site, s), address(s), shot=shown_shot, held=_held_line(db, [site]),
                   also=also)
    if shown_shot:
        notify.ops_photo(Path(str(shot)), text, buttons=BUTTONS, step=True)
    else:
        notify.ops(text, buttons=BUTTONS, step=True)
    return True


def adopt(db: DB, site: str, p: dict, at: datetime | None = None) -> bool:
    """An account pause with a human-step page that has no record (one made before WO56, or by a direct pause): its
    step begins now — the one message. A first challenge waited out quietly is left to its retry. True when said."""
    if pending(db, site):
        return False
    page, reason = p.get("page"), p.get("reason") or ""
    if page == "challenge" and site in (loads(db.kv_get(CHALLENGED)) or {}):
        return False
    if kind_of(page, reason) is None:
        return False
    return begin(db, site, page, reason, at=at)


# ---------------------------------------------------------------- the held page, read every 10 seconds

def seen(db: DB, site: str, page: str | None, url: str | None = None, at: datetime | None = None,
         held: bool = True) -> str | None:
    """The extension's reading of a step's held page (its `step_page` event): still a stop page → "held"; no page any
    more (the tab closed, the Chrome restarted) → "gone" — the site's self-test looks at it again now; a page that is
    the site's own again → "cleared" (a form / listing at once, any other page on the second reading in a row: a page
    between two states is no proof). None when no step is pending there."""
    data = _all(db)
    rec = data.get(site)
    if not rec:
        return None
    t = at or _now()
    page = str(page or "unreadable")
    rec.update(seen=_iso(t), seen_page=page if held else "gone", seen_url=(url or None) and str(url)[:200])
    if not held or page == "gone":
        rec["good"] = 0
        retest = not rec.get("retest")
        rec["retest"] = rec.get("retest") or _iso(t)
        data[site] = rec
        _save(db, data)
        if retest:                                 # once: its pause's self-test now (it opens the page again)
            _test_now(db, site, t)
        return "gone"
    if page in STOPS or page in ("unreadable", "loading"):
        rec["good"] = 0
        rec.pop("retest", None)                    # held again: a later loss asks for a fresh look again
        data[site] = rec
        _save(db, data)
        return "held"
    rec["good"] = int(rec.get("good") or 0) + 1
    data[site] = rec
    _save(db, data)
    if page in GOOD or rec["good"] >= 2:
        clear(db, site, f"its page is {page} now", at=t)
        return "cleared"
    return "clearing"


def _test_now(db: DB, site: str, t: datetime) -> None:
    """The step's page is gone: the site's self-test is due now (it opens the page again; still there → held again,
    no new message; clear → the site resumes)."""
    from thrift_agent import health
    hs = loads(db.kv_get(health.HEALTH)) or {}
    if site in hs and not hs[site].get("owner"):
        hs[site]["due"] = _iso(t)
        db.kv_set(health.HEALTH, json.dumps(hs))


def recheck(db: DB, site: str, at: datetime | None = None) -> None:
    """Look at the step again now: its site's self-test is due (Poshmark's page left its sign-in; "done")."""
    _test_now(db, site, at or _now())


# ---------------------------------------------------------------- a step ends

def _end(db: DB, site: str, why: str, at: datetime | None = None) -> bool:
    """The step's record ends: its event, the log, ONE "✅ <Site> back — posting resumed". True when there was one."""
    data = _all(db)
    rec = data.pop(site, None)
    if rec is None:
        return False
    _save(db, data)
    t = at or _now()
    since = _when(rec.get("since")) or t
    person = bool(rec.get("shown") or rec.get("done"))
    record(db, site, rec.get("kind") or "login", rec.get("page") or rec.get("kind"), since, t, person, why=why,
           shown=rec.get("shown"), reminders=max(0, len(rec.get("said") or []) - 1))
    from thrift_agent import health, quiet
    held = held_up(db, site)
    _backlog_begin(db, site, held, t)                       # WO69: its backlog, and ONE line once it is through
    n = held["takedowns"]
    order = f" First {n} take-down{'s' if n != 1 else ''}, then the rest." if n else ""
    if quiet.signin(t, db):                                 # WO69: signed in inside the quiet hours ("signin now")
        left = [mp for mp in data if mp != site]
        rest = (f" Still waiting: {_names(left)}." if left else
                f" The Mac rests again until {quiet.clock(quiet.resume_at(t) or t)} — posting resumes then.")
        notify.ops(f"✅ {LABEL.get(site, site)} back — signed in at {_clock(t)}.{rest}"
                   + (f" Then: {held_text(held)}." if held_text(held) else ""), step=True)
        if not left:
            quiet.end_signin(db, f"{site} cleared, no step left")
        return True
    notify.ops(f"✅ {LABEL.get(site, site)} back — posting resumed{health.going_text(db, site)} (its check cleared at "
               f"{_clock(t)}).{order}", step=True)
    return True


def clear(db: DB, site: str, why: str = "its page cleared", at: datetime | None = None) -> bool:
    """The step cleared (its page, or "done" and the self-test): the ✅ line once, the site resumed. True when it
    was pending."""
    if not _end(db, site, why, at):
        return False
    from thrift_agent import health
    health.resume(db, site, f"the human step cleared: {why}", say=False)
    return True


def ended(db: DB, site: str, why: str = "", page: str | None = None) -> bool:
    """health.resume's hook: the site's pause ended (its self-test passed, the owner resumed it) — a human step there
    ends with its own ✅ line (True: health says nothing more); a first "Just a moment" waited out quietly (`page`
    "challenge": the pause's own) is recorded as a check that passed by itself on its retry (no line)."""
    if _end(db, site, why or "its pause ended"):
        return True
    seen_ = loads(db.kv_get(CHALLENGED)) or {}
    if site not in seen_:
        return False
    first = _when(seen_.pop(site, None))
    db.kv_set(CHALLENGED, json.dumps(seen_))
    if first is not None and page == "challenge":
        record(db, site, "challenge", "challenge", first, _now(), False, why=why or "its retry passed")
    return False


def record(db: DB, site: str, kind: str, page: str | None, at: datetime, cleared_at: datetime | None,
           person_needed: bool, **extra) -> dict:
    """WO56 §4: every human step logged — event `human_step` {site, kind, page, at, cleared_at, seconds, person_needed}
    and the small kv `human_step_log` (the last LOG_MAX), for `thrift doctor` and "more than once a day?"."""
    row = {"site": site, "kind": kind, "page": page, "at": _iso(at), "cleared_at": _iso(cleared_at) if cleared_at else None,
           "seconds": round((cleared_at - at).total_seconds()) if cleared_at else None, "person_needed": person_needed,
           **{k: v for k, v in extra.items() if v is not None}}
    db.log(None, "human_step", row)
    log = loads(db.kv_get(LOG)) or []
    db.kv_set(LOG, json.dumps([*log, row][-LOG_MAX:]))
    return row


def on_ext_event(db: DB, ev: dict, at: datetime | None = None) -> str | None:
    """The extension's own events about the steps (bridge.EXT_EVENTS): `step_page` (the held page, every 10 s) →
    `seen`; `challenge` {state: "cleared", seconds} — a "Just a moment" that passed by itself on a job's page → its
    `human_step` record (person_needed false), nothing said."""
    kind = ev.get("event")
    site = str(ev.get("site") or "")
    if site not in LABEL:
        return None
    if kind == "step_page":
        return seen(db, site, ev.get("page"), ev.get("url"), at=at, held=bool(ev.get("held", True)))
    if kind == "step_shown":
        data = _all(db)
        if site in data:
            data[site]["shown"] = _iso(at or _now())
            _save(db, data)
        if "focused" in ev or "error" in ev:                 # WO69: what its window shows, for the one answer
            show_result(db, site, ok=not ev.get("error"), focused=ev.get("focused"), state=ev.get("state"),
                        shot=ev.get("shot"), why=ev.get("error") or "", url=ev.get("url"), page=ev.get("page"),
                        fresh=ev.get("fresh"), at=at)
        return "shown"
    if kind == "challenge" and ev.get("state") == "cleared":
        t = at or _now()
        try:
            secs = max(0.0, float(ev.get("seconds") or 0))
        except (TypeError, ValueError):
            secs = 0.0
        record(db, site, "challenge", "challenge", t - timedelta(seconds=secs), t, False, mode=ev.get("mode"),
               by="the page itself")
        return "challenge cleared"
    return None


# ---------------------------------------------------------------- the owner's words: show, later, done

_WORD = re.compile(r"^\s*/?\s*(show|later|done)\s*(poshmark|depop|vinted)?\s*[.!]*\s*$", re.I)


def command(text: str | None) -> tuple[str, str | None] | None:
    """("show" | "later" | "done", the site named or None) for the owner's reply in the private chat, else None."""
    m = _WORD.match(text or "")
    if not m:
        return None
    return m[1].lower(), (m[2].lower() if m[2] else None)


def ask(db: DB, word: str, site: str | None = None, at: datetime | None = None, reply_to=None,
        asked_at: datetime | None = None) -> list[str]:
    """The worker's side of a reply: the ask recorded for the poster (its housekeeping and the bridge's watch take it
    within ~15 s). Returns the sites it is for (every pending one when none is named). WO69: "show" is ONE request
    for all those sites (`request_show`), answered once with what the Mac's screen really shows."""
    if word == "show":
        return request_show(db, [site] if site else None, reply_to=reply_to, at=at, asked_at=asked_at)
    data = _all(db)
    sites = [site] if site in data else ([] if site else list(data))
    if not sites:
        return []
    t = at or _now()
    asks = loads(db.kv_get(ASKS)) or {}
    for mp in sites:
        asks.setdefault(mp, {})[word] = _iso(t)
    db.kv_set(ASKS, json.dumps(asks))
    db.log(None, "human_step_ask", {"word": word, "sites": sites})
    return sites


def quiet_text(end: str = "2:00 PM") -> str:
    """WO69: "show" inside the quiet hours (answered by the quiet tick, quietctl.peek, with a [Sign in now] button)."""
    return (f"Quiet hours until {end}. Reply signin now to open just the sign-in windows now (nothing else runs), or "
            f"I'll open them at {end}.")


# ---------------------------------------------------------------- WO69 §2.6: the cause, at root (live 2026-11-23/25)
# Google Chrome updated itself 157 → 158 on Sun Nov 23 5:39 PM; at each agent browser's first start under 158 Chrome
# couldn't decrypt what 157 had stored there ("Failed to decrypt token for service AccountId-…") and dropped every
# cookie — the Thrift Chrome (Vinted, Depop) signed out Sun 5:49 PM, Poshmark's browser Wed 5:45 PM — and on Wed the
# Thrift Chrome's extension list was rebuilt without our unpacked extension (only its service-worker bookkeeping
# left): no Depop / Vinted job ran for a day and "show" had nothing to show with.

CHROME_APP_PLIST = Path("/Applications/Google Chrome.app/Contents/Info.plist")
CHROME_UPDATE_WITHIN = timedelta(days=3)  # a step this soon after Chrome updated itself names the update as its cause
EXT_MISSING_WHY = ("the agent's extension isn't installed in the Thrift Chrome any more (Chrome dropped it) — on the "
                   "Mac: open the Thrift Chrome (its Dock icon, ⌘N), chrome://extensions → Developer mode on → Load "
                   "unpacked → ⌘⇧G → ~/thrift-agent/ext → Select")
EXT_MISSING_LINE = ("🧩 The Thrift Chrome lost the agent's extension — Chrome no longer lists it (its own extension "
                    "list says so), so Depop and Vinted can't post, read orders or show a sign-in. One step on the Mac: "
                    "open the Thrift Chrome (its Dock icon, ⌘N), go to chrome://extensions, turn on Developer mode "
                    "(top right), Load unpacked → ⌘⇧G → ~/thrift-agent/ext → Select. Its token is kept; the agent sees "
                    "it within a minute.")


def extension_id(path) -> str:
    """Chrome's id for an unpacked extension: the SHA-256 of its folder's absolute path, the first 32 hex digits
    written with a–p (so ~/thrift-agent/ext on the Mac is daelhjobjlkgfidohibnmhejnkgeadcf — the key found live)."""
    import hashlib
    digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:32]
    return "".join(chr(ord("a") + int(c, 16)) for c in digest)


def extension_installed(profile=None, ext_dir=None) -> bool | None:
    """Is the agent's extension installed in the Thrift Chrome — read from that profile's own extension registry
    (Default/Secure Preferences, else Default/Preferences: an entry with its install record, path or location)?
    False: Chrome dropped it (only service-worker bookkeeping left, or no entry). None: unknown (not the Mac, no
    profile, unreadable). Read only."""
    if profile is None:
        if not _on_mac():
            return None
        profile = Path.home() / "thrift" / "chrome-cross"
    if ext_dir is None:
        from thrift_agent.bridge import EXT_DIR
        ext_dir = EXT_DIR
    eid = extension_id(Path(ext_dir).resolve())
    seen = False
    for name in ("Secure Preferences", "Preferences"):
        p = Path(profile) / "Default" / name
        try:
            prefs = json.loads(p.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
        seen = True
        entry = (((prefs.get("extensions") or {}).get("settings") or {}).get(eid)) or {}
        if entry.get("path") or entry.get("location") is not None or entry.get("manifest"):
            return True
    return False if seen else None


def chrome_update(plist=None) -> tuple[str, datetime] | None:
    """(Google Chrome's version, when its app was last replaced) — its Info.plist; None elsewhere / unreadable."""
    p = Path(plist) if plist is not None else CHROME_APP_PLIST
    if plist is None and not _on_mac():
        return None
    try:
        import plistlib
        version = str(plistlib.loads(p.read_bytes()).get("CFBundleShortVersionString") or "")
        return version, datetime.fromtimestamp(p.stat().st_mtime, timezone.utc)
    except Exception:  # noqa: BLE001 — the cause line is a help
        return None


def chrome_cause(t: datetime) -> str:
    """" Likely cause: Google Chrome updated itself to 158.0.8127.88 on Sun 5:39 PM — …" for a step that began within
    CHROME_UPDATE_WITHIN after it, else ""."""
    got = chrome_update()
    if not got:
        return ""
    version, when = got
    if not (timedelta(0) <= t - when <= CHROME_UPDATE_WITHIN):
        return ""
    return (f" Likely cause: Google Chrome updated itself to {version} on {when.astimezone():%a} {_clock(when)} — an "
            "update can sign the agent's browsers out; signing in again is all it takes.")


def signin_closed_text(left, back: str) -> str:
    """WO69: "signin now" closed again after 30 minutes without a sign-in (parallel.signin_tick)."""
    return (f"The sign-in windows close again after 30 minutes — {_names(left)} still "
            f"wait{'s' if len(left) == 1 else ''}. Tap Show at {back} (or reply signin now to open them again).")


def _cannot_show(db: DB, t: datetime, s=None) -> str | None:
    """WO69: why nothing can come up on the Mac's screen now, in her words — else None (the poster will show it)."""
    from thrift_agent import daily, power, quiet
    if quiet.state(t, db) == "quiet":
        return quiet_text(quiet.clock(quiet.resume_at(t) or t))
    if power.lid_closed() is True:
        return ("The Mac's lid is closed, so nothing can come up on its screen. Open the lid (or connect Screen "
                "Sharing once it's open), then tap Show again.")
    try:
        running = daily.poster_now(db, t).running
    except Exception:  # noqa: BLE001 — unknown: the poster is asked; the worker's fallback answers if it doesn't
        running = True
    if not running:
        return ("The Mac's poster isn't running right now, so the sign-in windows can't be opened — it comes back "
                "by itself; tap Show again in a few minutes ('doctor' shows what the Mac is doing).")
    return None


def answer(db: DB, word: str, site: str | None = None, at: datetime | None = None, s=None, reply_to=None,
           asked_at: datetime | None = None) -> tuple[str | None, list | None]:
    """WO69: the worker's answer to "show" / "later" / "done" (and their buttons) in the private chat: (text to send
    now or None, its buttons). "show" sends nothing now when the poster will show the windows: ITS reply, with a
    picture of what is on the screen, is the answer (within a minute; the worker's own fallback after
    FALLBACK_AFTER)."""
    t = at or _now()
    data = _all(db)
    if not data or (site and site not in data):
        return NOTHING, None
    if word == "show":
        if why := _cannot_show(db, t, s):
            from thrift_agent import quiet
            return why, (SIGNIN_BUTTONS if quiet.state(t, db) == "quiet" else None)
        request_show(db, [site] if site else None, reply_to=reply_to, at=t, asked_at=asked_at)
        return None, None
    sites = ask(db, word, site, t)
    names = _names(sites)
    if word == "later":
        return (f"✓ No reminder about {names} for 12 hours — {'it still waits' if len(sites) == 1 else 'they still wait'}"
                f"; tap Show (or reply show) when you're at a screen."), None
    return (f"✓ Looking at {names} again now — “✅ {LABEL.get(sites[0], sites[0])} back” comes as soon as its page is "
            f"clear."), None


def reply(db: DB, word: str, site: str | None = None, at: datetime | None = None, s=None, reply_to=None) -> str:
    """The answer's text ("" when the poster's confirmation is the answer)."""
    return answer(db, word, site, at, s, reply_to)[0] or ""


# ---------------------------------------------------------------- WO69: one "show", one answer

def _req(db: DB) -> tuple[dict | None, str | None]:
    raw = db.kv_get(SHOW_REQ)
    try:
        req = json.loads(raw) if raw else None
    except ValueError:
        req = None
    return (req if isinstance(req, dict) else None), raw


def request_show(db: DB, sites=None, reply_to=None, at: datetime | None = None, asked_at: datetime | None = None,
                 why: str = "show") -> list[str]:
    """The owner's "show" (or "signin now"): ONE request for `sites` (every pending one when None), each site's window
    put in front by its own browser, the sites side by side in ORDER. A new request replaces an older one. Returns
    the sites."""
    data = _all(db)
    want = sorted({x for x in (sites or list(data)) if x in data}, key=_order)
    if not want:
        return []
    t = at or _now()
    req = {"id": f"{t:%H%M%S}-{secrets.token_hex(3)}", "at": _iso(t), "sites": want, "reply_to": reply_to,
           "asked_at": _iso(asked_at) if asked_at else None, "why": why, "answered": None}
    for mp in want:
        db.conn.execute("DELETE FROM kv WHERE key IN (?, ?)", (SHOWN + mp, TAKEN + mp))
    db.kv_set(SHOW_REQ, json.dumps(req))
    db.log(None, "human_step_ask", {"word": "show", "sites": want, "why": why, "reply_to": reply_to})
    return want


def take_show(db: DB, sites, at: datetime | None = None) -> list[str]:
    """The poster's side: the sites among `sites` of the owner's open request not taken yet (each taken once)."""
    req, _raw = _req(db)
    if not req or req.get("answered"):
        return []
    out = []
    for mp in req.get("sites") or []:
        if mp not in sites or not pending(db, mp):
            continue
        took = loads(db.kv_get(TAKEN + mp)) or {}
        if took.get("req") == req["id"]:
            continue
        db.kv_set(TAKEN + mp, json.dumps({"req": req["id"], "at": _iso(at or _now())}))
        out.append(mp)
    return out


def slot(db: DB, site: str) -> tuple[int, int]:
    """(its place, how many) on the screen for the open request: Poshmark left, Vinted right (one site: (0, 1))."""
    req, _raw = _req(db)
    sites = (req or {}).get("sites") or [site]
    return (sites.index(site), len(sites)) if site in sites else (0, 1)


def bounds(screen: tuple[int, int, int, int], place: int, of: int) -> dict:
    """The window's place on the screen (left, top, width, height): the whole screen for one, side by side for more."""
    left, top, width, height = (int(v) for v in screen)
    of = max(1, int(of))
    w = width // of
    return {"left": left + w * max(0, min(place, of - 1)), "top": top, "width": w, "height": height}


def show_result(db: DB, site: str, ok: bool, focused=None, state=None, shot=None, why: str = "", url=None, page=None,
                fresh=None, at: datetime | None = None) -> str | None:
    """What a site's window shows after the show (its browser's own reading): in front or not, its picture, or why
    it didn't come up. Then the one answer when every site has spoken. Returns the answer's text when it went now."""
    req, _raw = _req(db)
    if not req or site not in (req.get("sites") or []):
        return None
    t = at or _now()
    db.kv_set(SHOWN + site, json.dumps({"req": req["id"], "ok": bool(ok), "focused": focused, "state": state,
                                        "shot": str(shot) if shot else None, "why": str(why or "")[:400],
                                        "url": (str(url)[:200] if url else None), "page": page, "fresh": fresh,
                                        "at": _iso(t)}))
    db.log(None, "human_step_shown", {"site": site, "ok": bool(ok), "focused": focused, "state": state,
                                      "why": str(why or "")[:200], "fresh": fresh})
    return confirm_show(db, at=t)


def _cas(db: DB, key: str, old: str | None, new: str) -> bool:
    """Compare-and-set one kv row (the worker and both poster threads may answer: only one does)."""
    cur = db.conn.execute("UPDATE kv SET value=? WHERE key=? AND value=?", (new, key, old))
    return cur.rowcount == 1


def confirm_show(db: DB, at: datetime | None = None, force: bool = False, s=None) -> str | None:
    """WO69: ONE answer to the owner's "show", once every site of it has reported (or CONFIRM_WAIT after a browser
    took it; `force`: the worker's fallback) — what is really on the Mac's screen, with a picture. Returns its text
    when it went now (by this caller), else None."""
    req, raw = _req(db)
    if not req or req.get("answered"):
        return None
    t = at or _now()
    sites = req.get("sites") or []
    results = {}
    for mp in sites:
        r = loads(db.kv_get(SHOWN + mp)) or {}
        if r.get("req") == req["id"]:
            results[mp] = r
    asked = _when(req.get("at")) or t

    def decided(mp: str) -> bool:          # its window spoke, or its browser took it CONFIRM_WAIT ago (a cold Thrift
        if mp in results:                  # Chrome starts within that), or nobody took it in FALLBACK_AFTER
            return True
        if not pending(db, mp):            # live 2026-11-27: she signed in before its window spoke — done
            return True
        took = loads(db.kv_get(TAKEN + mp)) or {}
        when = _when(took.get("at")) if took.get("req") == req["id"] else None
        if when is not None:
            return (t - when).total_seconds() >= CONFIRM_WAIT
        return (t - asked).total_seconds() >= FALLBACK_AFTER
    if not force and not all(decided(mp) for mp in sites):
        return None
    if not _cas(db, SHOW_REQ, raw, json.dumps({**req, "answered": _iso(t)})):
        return None                                        # another process / thread answered it
    text, pic = show_answer(db, req, results, t, asked, s=s)
    if pic is not None:
        notify.ops_photo(pic, text, reply_to=req.get("reply_to"), step=True)
    else:
        notify.ops(text, reply_to=req.get("reply_to"), step=True, once=False)
    db.log(None, "human_step_show_answered", {"sites": sites, "ok": [mp for mp, r in results.items() if r.get("ok")],
                                              "picture": bool(pic), "forced": force})
    return text


def overdue_show(db: DB, at: datetime | None = None, s=None) -> str | None:
    """The worker's fallback: a "show" nobody answered FALLBACK_AFTER after it was asked (the poster busy, stopped,
    stuck) — answered now with what is known. Returns the text when it went."""
    req, _raw = _req(db)
    t = at or _now()
    if not req or req.get("answered") or (t - (_when(req.get("at")) or t)).total_seconds() < FALLBACK_AFTER:
        return None
    return confirm_show(db, at=t, force=True, s=s)


def _doing(kinds) -> str:
    kinds = set(kinds)
    if kinds <= {"login", "verify"}:
        return "sign in"
    if kinds <= {"captcha", "challenge"}:
        return "do the check"
    return "sign in / do the check"


def show_answer(db: DB, req: dict, results: dict, t: datetime, asked: datetime, s=None) -> tuple[str, Path | None]:
    """The one answer's words and picture: which windows are on the Mac's screen now (side by side), which didn't
    come up and why, a window that may be behind another, a locked screen, a Mac that was asleep when she asked."""
    sites = req.get("sites") or []
    up = [mp for mp in sites if (results.get(mp) or {}).get("ok")]
    data = _all(db)
    # live 2026-11-27 12:15 AM: the owner signed in to Vinted 50 s after "show", before its window reported — the
    # answer said "Nothing came up … tap Show again" a minute after "✅ Vinted back". A site whose step cleared is done.
    done = [mp for mp in sites if mp not in up and mp not in data]
    down = [mp for mp in sites if mp not in up and mp not in done]
    parts = []
    asked_at = _when(req.get("asked_at")) or asked
    if t - asked_at > LATE_ASK:
        parts.append(f"(You asked at {_clock(asked_at)} — the Mac couldn't answer then; it can now.)")
    if up:
        both = "on both" if len(up) == 2 else ("on each" if len(up) > 2 else "there")
        side = ", side by side" if len(up) > 1 else ""
        verb = "is" if len(up) == 1 else "are"
        parts.append(f"✓ {_names(up)} {verb} open on the Mac's screen now ({_clock(t)}){side} — {_doing((data.get(mp) or {}).get('kind') for mp in up)} "
                     f"{both}.")
        behind = [mp for mp in up if (results.get(mp) or {}).get("focused") is False]
        if behind:
            parts.append(" ".join(f"{LABEL.get(mp, mp)}'s window may be behind another one — look for the Chrome "
                                  f"window titled “{title(mp, (data.get(mp) or {}).get('kind'))}”." for mp in behind))
        screen = screen_state()
        if screen.get("locked"):
            parts.append("The Mac's screen is locked — unlock it first (in Screen Sharing), the windows are behind "
                         "the lock screen.")
        parts.append("Type the password or code yourself — the agent never does; “✅ … back” comes by itself once "
                     "you're in.")
    for mp in down:
        why = (results.get(mp) or {}).get("why") or "its window didn't answer"
        if why == EXT_MISSING_WHY:              # WO69 §2.6: tapping again can't help — the one step first
            parts.append(f"✗ {LABEL.get(mp, mp)}: couldn't open its sign-in window — {why}; then tap Show again.")
        else:
            parts.append(f"✗ {LABEL.get(mp, mp)}: couldn't open its sign-in window ({why}) — tap Show again in a "
                         "minute.")
    if done:
        parts.append(f"✓ {_names(done)}: already done — nothing more to do there.")
    if not up and down:
        parts.insert(0, "Nothing came up on the Mac's screen.")
    shots = [Path(r["shot"]) for mp in up if (r := results.get(mp)) and r.get("shot") and Path(r["shot"]).is_file()]
    pic = screen_picture(shots, _pic_path(db, s)) if up else None
    return " ".join(parts), pic


def _pic_path(db: DB, s=None) -> Path:
    try:
        if s is None:
            from thrift_agent.config import settings
            s = settings()
        d = s.path("failed") / "shots"
    except Exception:  # noqa: BLE001 — beside the database, else a temp folder
        d = Path(getattr(db, "path", ".")).parent / "shots"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"human-step-show-{_now():%Y%m%d-%H%M%S}.jpg"


def _on_mac() -> bool:
    return sys.platform == "darwin"


def screen_state() -> dict:
    """The Mac's screen as macOS reports it, without any permission prompt: {"locked": True | False | None} (IOKit's
    console session, `ioreg -n Root -d1 -a`). Elsewhere / unreadable: None."""
    if not _on_mac():
        return {"locked": None}
    try:
        import plistlib
        out = subprocess.run(["ioreg", "-n", "Root", "-d1", "-a"], capture_output=True, timeout=10).stdout
        root = plistlib.loads(out) if out else {}
        users = root.get("IOConsoleUsers") or []
        mine = [u for u in users if isinstance(u, dict) and u.get("kCGSSessionOnConsoleKey")] or users
        locked = any(bool(u.get("CGSSessionScreenIsLocked")) for u in mine if isinstance(u, dict))
        return {"locked": locked}
    except Exception:  # noqa: BLE001 — unknown, never a reason not to answer
        return {"locked": None}


def screen_capture_allowed() -> bool:
    """macOS's Screen Recording permission for this process, asked WITHOUT a prompt (CGPreflightScreenCaptureAccess):
    a picture of the whole screen only when it was granted — never a permission dialog on her screen."""
    if not _on_mac():
        return False
    try:
        import ctypes
        import ctypes.util
        cg = ctypes.cdll.LoadLibrary(ctypes.util.find_library("CoreGraphics") or
                                     "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        fn = cg.CGPreflightScreenCaptureAccess
        fn.restype = ctypes.c_bool
        return bool(fn())
    except Exception:  # noqa: BLE001
        return False


def screen_picture(shots: list[Path], out: Path) -> Path | None:
    """The picture for the answer: the Mac's whole screen when macOS allows it (no prompt, `screen_capture_allowed`),
    else the windows' own pictures side by side (what each browser drew in its window). None without any."""
    if screen_capture_allowed():
        try:
            r = subprocess.run(["screencapture", "-x", "-t", "jpg", str(out)], capture_output=True, timeout=20)
            if r.returncode == 0 and out.is_file() and out.stat().st_size > 0:
                return out
        except Exception:  # noqa: BLE001 — the windows' own pictures instead
            pass
    shots = [p for p in shots if p.is_file()]
    if not shots:
        return None
    if len(shots) == 1:
        return shots[0]
    try:
        from PIL import Image
        imgs = [Image.open(p).convert("RGB") for p in shots]
        h = min(800, max(i.height for i in imgs))
        imgs = [i.resize((max(1, round(i.width * h / i.height)), h)) for i in imgs]
        sheet = Image.new("RGB", (sum(i.width for i in imgs) + 8 * (len(imgs) - 1), h), (40, 40, 40))
        x = 0
        for i in imgs:
            sheet.paste(i, (x, 0))
            x += i.width + 8
        sheet.save(out, "JPEG", quality=85)
        return out
    except Exception:  # noqa: BLE001 — one window's picture is still a picture
        return shots[0]


def shown(db: DB, site: str, at: datetime | None = None) -> None:
    data = _all(db)
    if site in data:
        data[site]["shown"] = _iso(at or _now())
        _save(db, data)


def for_bridge(db: DB) -> dict:
    """The pending steps the Thrift Chrome holds (Depop / Vinted): {site: {"label", "kind", "since"}} — what the bridge
    hands the extension (its tab kept in a window of its own, titled "<Site> — sign in here" (WO69), read every
    10 s)."""
    return {mp: {"label": title(mp, rec.get("kind")), "kind": rec.get("kind"), "since": rec.get("since")}
            for mp, rec in _all(db).items() if mp in EXTENSION_SITES}


# ---------------------------------------------------------------- WO69: the backlog after a sign-in

def _backlog_begin(db: DB, site: str, held: dict, t: datetime) -> None:
    if not any(held.values()):
        return
    data = loads(db.kv_get(BACKLOG)) or {}
    data[site] = {"cleared_at": _iso(t), "held": held}
    db.kv_set(BACKLOG, json.dumps(data))


def backlog_tick(db: DB, at: datetime | None = None) -> list[str]:
    """From the poster's housekeeping: a site whose backlog (after its sign-in) is through — no take-down, item or
    price drop of it waiting — gets ONE private line with what went through; one still waiting after
    BACKLOG_GIVE_UP gets one line saying what waits. Returns the sites said."""
    data = loads(db.kv_get(BACKLOG)) or {}
    if not data:
        return []
    t = at or _now()
    out = []
    for site, rec in list(data.items()):
        if pending(db, site):
            continue                                       # paused again: its next sign-in starts a new backlog
        since = _when(rec.get("cleared_at")) or t
        now_held = held_up(db, site)
        done = _done_since(db, site, since)
        if any(now_held.values()) and t - since < BACKLOG_GIVE_UP:
            continue
        data.pop(site)
        label = LABEL.get(site, site)
        did = held_text(done).replace(" (sold elsewhere — still for sale there)", "").replace(" waiting to post", "")
        if not any(now_held.values()):
            notify.ops(f"✓ {label}'s backlog after the sign-in is done" + (f": {did}." if did else "."))
        else:
            notify.ops(f"⏳ {label}'s backlog after the sign-in isn't through after a day" + (f" — done: {did}" if did
                       else "") + f"; still waiting: {held_text(now_held)}.")
        db.log(None, "human_step_backlog", {"site": site, "done": done, "left": now_held})
        out.append(site)
    db.kv_set(BACKLOG, json.dumps(data))
    return out


def _done_since(db: DB, site: str, since: datetime) -> dict:
    """What went through on `site` since the sign-in: take-downs done, listings posted, price drops done."""
    iso = _iso(since)
    q = db.conn.execute
    out = {"takedowns": 0, "items": 0, "drops": 0}
    for key, sql in (("takedowns", "SELECT COUNT(*) FROM takedowns WHERE marketplace=? AND status IN ('done', 'not_found', 'sold') AND "
                                   "COALESCE(done_at, fetched_at) >= ?"),
                     ("items", "SELECT COUNT(*) FROM listings WHERE marketplace=? AND status='posted' AND posted_at >= ?"),
                     ("drops", "SELECT COUNT(*) FROM price_changes WHERE marketplace=? AND status IN ('done', 'not_found', 'sold') AND "
                               "COALESCE(done_at, updated_at) >= ?")):
        try:
            out[key] = int(q(sql, (site, iso)).fetchone()[0] or 0)
        except Exception:  # noqa: BLE001 — a column another version lacks: that count is 0
            out[key] = 0
    return out


# ---------------------------------------------------------------- the reminders (the poster's housekeeping)

def _after_quiet(since: datetime, t: datetime, rec: dict, s=None) -> str | None:
    """"due" when the step was pending through a quiet window that ended 5+ minutes ago with no reminder since its end;
    "wait" inside the 5 minutes after one (the 2:05 PM reminder is the one); else None."""
    from thrift_agent import quiet
    q = quiet.cfg(s)
    said = [x for x in (_when(v) for v in rec.get("said") or []) if x is not None]
    for a, b in reversed(quiet.windows(t - timedelta(days=2), t, q)):
        if b > t or since >= a:
            continue
        if any(x >= b for x in said):
            return None
        return "due" if t >= b + AFTER_QUIET else "wait"
    return None


def tick(db: DB, at: datetime | None = None, s=None) -> list[str]:
    """From the poster's housekeeping: the owner's "later" / "done" applied, and the reminders — every 12 h while a step
    is pending, once at 2:05 PM after the quiet hours, never more, none while snoozed. Returns the sites reminded."""
    t = at or _now()
    data = _all(db)
    if not data:
        return []
    asks = loads(db.kv_get(ASKS)) or {}
    took = False
    for mp, words in list(asks.items()):
        rec = data.get(mp)
        for word in ("later", "done"):
            when = _when(words.pop(word, None))
            if when is None:
                continue
            took = True
            if rec is None:
                continue
            if word == "later":
                rec["snooze"] = _iso(when + SNOOZE)
            else:
                rec["done"] = _iso(when)
                if not watching(db, mp, t):
                    _test_now(db, mp, t)            # its page isn't held: the self-test looks again now
        if not words:
            asks.pop(mp)
    if took:
        db.kv_set(ASKS, json.dumps(asks))
    due, awake, after = [], [], False
    addr = address(s)
    for mp, rec in data.items():
        since = _when(rec.get("since")) or t
        quiet_since = _when(rec.get("seen")) or since
        if (mp in EXTENSION_SITES and not rec.get("retest") and not watching(db, mp, t)
                and (t - quiet_since).total_seconds() > STALE_AFTER):
            # its page isn't being read (the Thrift Chrome quit for the quiet hours, crashed, or was never told): the
            # site's self-test opens it again now — once, until a reading comes (no test every turn)
            rec["retest"] = _iso(t)
            _test_now(db, mp, t)
            took = True
        snooze = _when(rec.get("snooze"))
        if snooze is not None and t < snooze:
            continue
        quiet_state = _after_quiet(since, t, rec, s)
        if quiet_state == "wait":
            continue
        awake.append(mp)                                   # not snoozed: named in a reminder that goes now
        said = [x for x in (_when(v) for v in rec.get("said") or []) if x is not None]
        last = max(said) if said else since
        if quiet_state != "due" and t - last < REMIND_EVERY:
            continue
        due.append(mp)
        after = after or quiet_state == "due"
    out = []
    if due:
        # WO69: ONE reminder naming every site waiting (not snoozed) and what each holds up, with its buttons
        named = sorted(awake, key=_order)
        notify.ops(reminder_all({mp: data[mp] for mp in named}, t, addr, _held_line(db, named)), buttons=BUTTONS,
                   step=True)
        for mp in named:
            data[mp]["said"] = [*(data[mp].get("said") or []), _iso(t)][-20:]
            db.log(None, "human_step_reminded", {"site": mp, "kind": data[mp].get("kind"), "after_quiet": after})
        out = named
    if took or out:
        _save(db, data)
    return out


# ---------------------------------------------------------------- thrift doctor

def doctor_lines(db: DB, at: datetime | None = None) -> list[str]:
    """A pending step (what, since when, its page held or not, when it was last read) and the last day's steps."""
    t = at or _now()
    out = []
    for mp, rec in _all(db).items():
        since = _when(rec.get("since")) or t
        seen_at = _when(rec.get("seen"))
        held = (f"its page held in the Thrift Chrome, read {round((t - seen_at).total_seconds())} s ago "
                f"({rec.get('seen_page')})" if seen_at and rec.get("seen_page") != "gone" else
                "its page isn't open now — the site's self-test opens it again" if mp in EXTENSION_SITES else
                "in Poshmark's own browser")
        snooze = _when(rec.get("snooze"))
        out.append(f"🔐 Human step: {LABEL.get(mp, mp)} wants a person — {WHAT.get(rec.get('kind'), 'a check')} since "
                   f"{_clock(since)} · {held}" + (f" · reminders snoozed until {_clock(snooze)}" if snooze and
                                                   snooze > t else "") + " · reply show in the private chat")
    if extension_installed() is False:                          # WO69 §2.6: the Thrift Chrome dropped our extension
        out.append(f"🧩 Extension: {EXT_MISSING_WHY}")
    day = [r for r in (loads(db.kv_get(LOG)) or []) if (w := _when(r.get("at"))) and t - w < timedelta(days=1)]
    if day:
        parts = [f"{LABEL.get(r.get('site'), r.get('site'))} {r.get('kind')} {_clock(_when(r['at']))}"
                 + (f" ({r['seconds']} s" + (", a person" if r.get("person_needed") else ", by itself") + ")"
                    if r.get("seconds") is not None else "") for r in day[-6:]]
        out.append(f"Human steps in the last day: {len(day)} — " + " · ".join(parts))
    return out
