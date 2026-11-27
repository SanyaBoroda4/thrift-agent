"""WO69 — a sign-in is always one "show" away (live 2026-11-25/26: Poshmark and Vinted waited 17 hours for a sign-in;
the owner looked at the Mac at 10:38 AM and found no window — by WO56's design nothing was on the screen until
"show", and in the quiet hours the poster wasn't running at all, so even "show" couldn't work).

§3's table: "show" with the held page gone opens the sign-in fresh, in front, titled, and the ONE reply carries a
picture; two sites side by side, one reply; in the quiet hours the quiet tick answers (and opens nothing) — "signin
now" opens only the sign-in windows, nothing else runs, and the quiet hours close again once they clear; the lid
closed / the Mac asleep / the poster not running is said plainly, never a false "it's on the screen"; the buttons
work like the words; the sign-in clearing says ✅ per site, take-downs first, and ONE line once the backlog is done; a
pending take-down on a paused site is named in the first message and the reminders. Fakes only: no network, no
launchd, no browser."""
from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from ext_fake import PNG

from thrift_agent import approve, crosslist, daily, health, humansteps, notify, quiet, quietctl, telegram
from thrift_agent import bridge as bm
from thrift_agent.config import Settings
from thrift_agent.db import DB
from thrift_agent.post import parallel, runner

NY = ZoneInfo("America/New_York")
TOKEN = "wo69-test-token-" + "h" * 30


def at(y, mo, d, h, mi=0, s=0):
    return datetime(y, mo, d, h, mi, s, tzinfo=NY).astimezone(timezone.utc)


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "state.db")


@pytest.fixture
def said(monkeypatch):
    out = SimpleNamespace(ops=[], photos=[], group=[], kw=[])

    def ops(text, **k):
        out.ops.append(text)
        out.kw.append(k)
        return True

    def ops_photo(path, caption, **k):
        out.photos.append((Path(path), caption))
        out.kw.append(k)
        return True
    monkeypatch.setattr(notify, "say", lambda text: out.ops.append(text))
    monkeypatch.setattr(notify, "ops", ops)
    monkeypatch.setattr(notify, "photo", lambda path, caption, **k: ops_photo(path, caption, **k))
    monkeypatch.setattr(notify, "ops_photo", ops_photo)
    monkeypatch.setattr(notify, "group", lambda text: out.group.append(text))
    monkeypatch.setattr(humansteps, "screen_capture_allowed", lambda: False)     # never the Mac's real screen
    monkeypatch.setattr(humansteps, "screen_state", lambda: {"locked": False})
    return out


def _poster_up(db):
    daily.poster_beat(db, pid=1, live=True, busy=None, next_at=None, paused=None, stopped=None)


def _sign_in_wanted(db, *sites):
    for mp in sites:
        if mp == "poshmark":
            crosslist.block(db, "poshmark", "not logged in to Poshmark in the poster profile")
        else:
            crosslist.block(db, mp, f"{mp}: not logged in in the Thrift Chrome — login page", "login")


class Page:
    """Poshmark's page in its own browser (Playwright's shape, what _poshmark_step uses)."""

    def __init__(self):
        self.url, self.closed, self.front, self.went, self.scripts, self.bounds = "", False, 0, [], [], []
        self.focus = True
        me = self

        class Cdp:
            async def send(self, method, params=None):
                if method == "Browser.getWindowForTarget":
                    return {"windowId": 7}
                me.bounds.append(params["bounds"])
                return {}

            async def detach(self):
                return None

        class Context:
            async def new_cdp_session(self, page):
                return Cdp()
        self.context = Context()

    async def add_init_script(self, script=None):
        self.scripts.append(script)

    async def goto(self, url):
        self.went.append(url)
        self.url = url

    async def evaluate(self, js):
        if "screen.avail" in js:
            return [0, 25, 1440, 875]
        if "hasFocus" in js:
            return {"visible": True, "focused": self.focus}
        return None

    async def bring_to_front(self):
        self.front += 1

    async def screenshot(self, path=None):
        Path(path).write_bytes(PNG)

    def is_closed(self):
        return self.closed

    async def close(self):
        self.closed = True


class Ctx:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page


class Sock:
    """A socket the bridge counts as an open extension link, keeping what it was sent."""
    ready = True
    hold_until = 0.0

    def __init__(self):
        self.sent = []

    def send(self, msg) -> bool:
        self.sent.append(msg)
        return True


def _browser(page):
    return SimpleNamespace(ctx=Ctx(page), step_page=None, step_until=0.0, lost=lambda why: None)


@pytest.fixture
def posh_sel(monkeypatch):
    from thrift_agent.post import poshmark
    monkeypatch.setitem(poshmark.SEL, "captcha", lambda p: SimpleNamespace(count=lambda: asyncio.sleep(0, 0)))


def _settings(tmp_path):
    return Settings({"paths": {"failed": str(tmp_path / "failed")}})


def _shown_event(site="vinted", focused=True, fresh=False):
    return {"event": "step_shown", "site": site, "focused": focused, "state": "normal", "url": "/member/login",
            "fresh": fresh, "image_b64": base64.b64encode(PNG).decode(), "image_type": "png"}


# ---------------------------------------------------------------- §3 row 1: the held page gone

def test_show_with_the_held_page_gone_opens_the_sign_in_fresh_in_front_titled_and_replies_with_a_picture(
        db, said, tmp_path, posh_sel):
    _sign_in_wanted(db, "poshmark")
    assert said.ops[-1].startswith("🔐 Poshmark wants you to sign in")
    assert "Nothing is on the Mac's screen until you tap Show." in said.ops[-1]
    assert said.kw[-1]["buttons"] == humansteps.BUTTONS                     # [Show on the Mac] [Later]
    page = Page()
    browser = _browser(page)                                               # no step page: the browser restarted
    assert humansteps.ask(db, "show", reply_to=31) == ["poshmark"]
    ps = {"poshmark": SimpleNamespace(base_url="https://poshmark.com", username="shop")}
    asyncio.run(parallel._poshmark_step(_settings(tmp_path), db, ps, browser))
    assert page.went == ["https://poshmark.com/login"] and page.front == 1     # opened fresh, in front
    assert "Poshmark — sign in here · " in page.scripts[0]                  # titled, kept across its navigations
    assert page.bounds[-1] == {"left": 0, "top": 25, "width": 1440, "height": 875}     # the whole screen
    (pic, caption), = said.photos
    assert pic.is_file() and re.match(r"✓ Poshmark is open on the Mac's screen now \(\d+:\d\d [AP]M\) — sign in there\.", caption)
    assert said.kw[-1]["reply_to"] == 31 and said.kw[-1]["step"] is True    # the reply to her "show"
    asyncio.run(parallel._poshmark_step(_settings(tmp_path), db, ps, browser))
    assert len(said.photos) == 1                                           # one answer per "show"


def test_vinted_s_window_reopened_by_the_extension_is_reported_and_answered_with_its_picture(db, said, tmp_path):
    _sign_in_wanted(db, "vinted")
    humansteps.ask(db, "show", reply_to=12)
    b = bm.Bridge(TOKEN)
    sock = Sock()
    b.sockets.add(sock)
    b.steps_source = lambda: humansteps.for_bridge(db)
    b.shows_source = lambda: [(mp, *humansteps.slot(db, mp)) for mp in humansteps.take_show(db, ["vinted", "depop"])]
    b.sync_steps()
    show, = [m for m in sock.sent if m["type"] == "show"]
    assert show == {"type": "show", "site": "vinted", "ms": 900000}       # one site: the whole screen
    steps = [m for m in sock.sent if m["type"] == "steps"][-1]
    assert steps["steps"]["vinted"]["label"] == "Vinted — sign in here"
    ev = runner.step_picture(_settings(tmp_path), _shown_event("vinted", fresh=True))
    assert "image_b64" not in ev and Path(ev["shot"]).is_file()           # the picture to a file, never the events
    humansteps.on_ext_event(db, ev)
    (pic, caption), = said.photos
    assert re.match(r"✓ Vinted is open on the Mac's screen now \(\d+:\d\d [AP]M\) — sign in there\.", caption) and pic.is_file()


# ---------------------------------------------------------------- §3 row 2: two sites, one reply

def test_show_for_two_sites_puts_both_side_by_side_and_answers_once(db, said, tmp_path, posh_sel):
    _sign_in_wanted(db, "vinted", "poshmark")
    assert "Vinted waits for a person too — Show opens both." in said.ops[-1]   # every site waiting, named
    assert humansteps.ask(db, "show", reply_to=5) == ["poshmark", "vinted"]
    assert humansteps.slot(db, "poshmark") == (0, 2) and humansteps.slot(db, "vinted") == (1, 2)
    assert humansteps.bounds((0, 25, 1440, 875), 1, 2) == {"left": 720, "top": 25, "width": 720, "height": 875}
    page = Page()
    ps = {"poshmark": SimpleNamespace(base_url="https://poshmark.com", username="shop")}
    asyncio.run(parallel._poshmark_step(_settings(tmp_path), db, ps, _browser(page)))
    assert page.bounds[-1] == {"left": 0, "top": 25, "width": 720, "height": 875}      # the left half
    assert said.photos == []                                               # Vinted's window hasn't spoken yet
    humansteps.on_ext_event(db, runner.step_picture(_settings(tmp_path), _shown_event("vinted")))
    (pic, caption), = said.photos
    assert re.match(r"✓ Poshmark and Vinted are open on the Mac's screen now \(\d+:\d\d [AP]M\), side by side — sign in "
                    r"on both\.", caption)
    from PIL import Image
    assert Image.open(pic).width > Image.open(Path(said.photos[0][0])).height     # both windows in one picture


def test_a_window_behind_another_a_locked_screen_and_one_that_never_came_are_said(db, said, tmp_path, monkeypatch):
    _sign_in_wanted(db, "vinted", "poshmark")
    t0 = datetime.now(timezone.utc)
    humansteps.ask(db, "show", at=t0)
    monkeypatch.setattr(humansteps, "screen_state", lambda: {"locked": True})
    humansteps.take_show(db, ["vinted"], at=t0)
    humansteps.on_ext_event(db, runner.step_picture(_settings(tmp_path), _shown_event("vinted", focused=False)),
                            at=t0 + timedelta(seconds=5))
    assert said.photos == [] and humansteps.confirm_show(db, at=t0 + timedelta(seconds=30)) is None
    text = humansteps.overdue_show(db, at=t0 + timedelta(seconds=humansteps.FALLBACK_AFTER + 1))
    assert "✓ Vinted is open on the Mac's screen now (" in text
    assert "Vinted's window may be behind another one — look for the Chrome window titled “Vinted — sign in here”." \
        in text
    assert "The Mac's screen is locked — unlock it first" in text
    assert "✗ Poshmark: couldn't open its sign-in window (its window didn't answer) — tap Show again in a minute." in text
    assert humansteps.overdue_show(db, at=t0 + timedelta(minutes=10)) is None           # once


# ---------------------------------------------------------------- §3 rows 3–4: the quiet hours

@pytest.fixture
def peek_env(tmp_path, monkeypatch, settings_override):
    s = settings_override(telegram={"enabled": True, "ops_chat_id": "555"}, paths={"db": str(tmp_path / "state.db")})
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:secret")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_IDS", "77")
    d = DB(s.path("db"))
    d.kv_set(approve.OFFSET_KEY, "41")
    return s, d


def _update(uid, text=None, data=None, when=None):
    when = when or at(2026, 11, 26, 10, 38)
    msg = {"message_id": uid, "chat": {"id": 555}, "from": {"id": 77}, "date": int(when.timestamp()), "text": text}
    if data:
        return {"update_id": uid, "callback_query": {"id": f"cb{uid}", "data": data, "from": {"id": 77},
                                                     "message": {**msg, "text": "🔐 Reminder"}}}
    return {"update_id": uid, "message": msg}


@pytest.mark.quiet_on
def test_show_in_the_quiet_hours_gets_the_quiet_answer_once_and_nothing_opens(peek_env, said):
    s, d = peek_env
    _sign_in_wanted(d, "vinted", "poshmark")
    now = at(2026, 11, 26, 10, 40)
    sent = []
    ups = [_update(42, text="show"), _update(43, data="hs:show")]
    out = quietctl.peek(now, s, d, fetch=lambda url: {"ok": True, "result": ups}, open_db=lambda: d,
                        send=lambda method, data: sent.append((method, data)))
    assert out == "none"
    msgs = [x for m, x in sent if m == "sendMessage"]
    assert len(msgs) == 2 and all(x["text"] == "Quiet hours until 2:00 PM. Reply signin now to open just the sign-in "
                                  "windows now (nothing else runs), or I'll open them at 2:00 PM." for x in msgs)
    assert msgs[0]["reply_markup"] == {"inline_keyboard": humansteps.SIGNIN_BUTTONS} and msgs[0]["reply_to_message_id"] == 42
    assert [m for m, _ in sent].count("answerCallbackQuery") == 1          # the tap's toast
    assert humansteps._req(d)[0] is None                                    # nothing opens
    assert quietctl.decide(now, d, s) == "stop"
    sent.clear()
    quietctl.peek(now + timedelta(minutes=2), s, d, fetch=lambda url: {"ok": True, "result": ups}, open_db=lambda: d,
                  send=lambda method, data: sent.append((method, data)))
    assert sent == []                                                       # each answered once
    assert d.kv_get(approve.OFFSET_KEY) == "41"                            # the offset never moved


@pytest.mark.quiet_on
def test_signin_now_in_the_quiet_hours_opens_only_the_sign_in_windows_then_closes_until_2_pm(peek_env, said,
                                                                                            monkeypatch):
    s, d = peek_env
    _sign_in_wanted(d, "vinted", "poshmark")
    now = at(2026, 11, 26, 10, 40)
    sent = []
    out = quietctl.peek(now, s, d, fetch=lambda url: {"ok": True, "result": [_update(44, text="signin now")]},
                        open_db=lambda: d, send=lambda method, data: sent.append((method, data)))
    assert out == "signin"
    assert sent[0][1]["text"].startswith("✓ Opening Poshmark and Vinted on the Mac's screen now — only the sign-in "
                                         "windows, nothing else runs until 2:00 PM.")
    assert quiet.state(now, d, s) == "signin" and quietctl.decide(now, d, s) == "signin"
    assert quiet.is_quiet(now, d, s) and quiet.closing(now, d, s)          # everything else stays quiet
    assert humansteps._req(d)[0]["sites"] == ["poshmark", "vinted"]        # the poster shows them, and answers
    # the poster in it: no stop asked, nothing new starts
    asked = []
    monkeypatch.setattr(quietctl, "ask_stop", lambda *a, **k: asked.append(a) or True)
    real_now = quiet._now
    monkeypatch.setattr(quiet, "_now", lambda n=None: n or now)
    assert parallel.quiet_hold(s, d, "any") and parallel.quiet_hold(s, d) and parallel.signin_only(s, d)
    assert asked == []
    # only the human step's own lines go to Telegram meanwhile
    monkeypatch.setattr(telegram, "quiet_now", lambda: True)
    monkeypatch.setattr(telegram, "signin_now", lambda: True)
    went = []
    monkeypatch.setattr(telegram, "http_post", lambda url, **k: went.append(url) or SimpleNamespace(
        status_code=200, json=lambda: {"ok": True, "result": {"message_id": 1}}, raise_for_status=lambda: None))
    with pytest.raises(telegram.QuietHours):
        telegram.post("t", "sendMessage", data={"chat_id": "1", "text": "a price card"})
    telegram.post("t", "sendMessage", data={"chat_id": "1", "text": "✅ Vinted back"}, quiet_ok=True)
    assert len(went) == 1
    # both signed in: ✅ each, then the quiet hours whole again (the poster asks for its stop; 2:00 PM as always)
    humansteps.clear(d, "vinted", "signed in", at=now + timedelta(minutes=3))
    assert said.ops[-1].startswith("✅ Vinted back — signed in at ") and "Still waiting: Poshmark." in said.ops[-1]
    assert quiet.state(now, d, s) == "signin"
    humansteps.clear(d, "poshmark", "signed in", at=now + timedelta(minutes=4))
    assert "The Mac rests again until 2:00 PM — posting resumes then." in said.ops[-1]
    assert quiet.state(now, d, s) == "quiet" and quietctl.decide(now, d, s) == "stop"
    assert parallel.quiet_hold(s, d, "any") and asked                      # its own stop asked
    assert quietctl.decide(at(2026, 11, 26, 14, 0), d, s, stopped=True) == "start"


@pytest.mark.quiet_on
def test_signin_now_closes_again_after_30_minutes_without_a_sign_in(peek_env, said):
    s, d = peek_env
    _sign_in_wanted(d, "vinted")
    now = at(2026, 11, 26, 10, 40)
    quiet.set_signin(d, now, s)
    assert parallel.signin_tick(s, d, now + timedelta(minutes=10)) is None
    assert parallel.signin_tick(s, d, now + timedelta(minutes=31)) == "gave up"
    assert said.ops[-1].startswith("The sign-in windows close again after 30 minutes — Vinted still waits.")
    assert not quiet.signin(now + timedelta(minutes=31), d, s)


@pytest.mark.quiet_on
def test_the_worker_at_2_pm_keeps_the_promise_quietly_and_never_answers_twice(peek_env, said, monkeypatch):
    s, d = peek_env
    _sign_in_wanted(d, "vinted")
    now = at(2026, 11, 26, 10, 40)
    quietctl.peek(now, s, d, fetch=lambda url: {"ok": True, "result": [_update(42, text="show"),
                                                                       _update(43, text="later")]},
                  open_db=lambda: d, send=lambda method, data: None)
    assert quietctl.peeked(d, 42)["answer"] == "quiet" and quietctl.peeked(d, 43)["answer"] == "later"
    sent = []

    class Bot:
        def send_message(self, text, buttons=None, reply_to=None):
            sent.append(text)
    monkeypatch.setattr(approve, "ops_bot_for", lambda s_: Bot())
    _poster_up(d)
    route = approve._route_ops(Settings({}), d, _update(42, text="show"))
    assert "shown now" in route and sent == []                             # opened at 2:00 PM, as promised
    assert humansteps._req(d)[0]["why"] == "after quiet"
    assert "answered in the quiet hours" in approve._route_ops(Settings({}), d, _update(43, text="later"))
    assert sent == []


# ---------------------------------------------------------------- §3 row 5: the Mac can't show it

def test_the_lid_closed_or_the_poster_not_running_is_said_and_never_a_false_on_the_screen(db, said, monkeypatch):
    from thrift_agent import power
    _sign_in_wanted(db, "vinted")
    monkeypatch.setattr(power, "lid_closed", lambda: True)
    text, buttons = humansteps.answer(db, "show")
    assert text.startswith("The Mac's lid is closed, so nothing can come up on its screen.")
    assert humansteps._req(db)[0] is None
    monkeypatch.setattr(power, "lid_closed", lambda: False)
    text, _ = humansteps.answer(db, "show")                                 # no poster heartbeat
    assert text.startswith("The Mac's poster isn't running right now")
    _poster_up(db)
    assert humansteps.answer(db, "show") == (None, None)                    # the poster answers, with its picture
    assert humansteps.answer(db, "show", "depop") == (humansteps.NOTHING, None)


def test_a_show_asked_while_the_mac_slept_says_so_in_its_answer(db, said, tmp_path):
    _sign_in_wanted(db, "vinted")
    t = datetime.now(timezone.utc)
    humansteps.request_show(db, at=t, asked_at=t - timedelta(minutes=40))
    humansteps.take_show(db, ["vinted"], at=t)
    humansteps.on_ext_event(db, runner.step_picture(_settings(tmp_path), _shown_event("vinted")), at=t)
    (_pic, caption), = said.photos
    assert caption.startswith("(You asked at ") and "the Mac couldn't answer then; it can now.)" in caption


def test_a_sign_in_done_before_its_window_reported_is_answered_as_done_never_tap_show_again(db, said):
    """Live 2026-11-27 12:14–12:16 AM: "show" for Vinted, the owner signed in 50 s later ("✅ Vinted back" at 12:15),
    and at 12:16 the one answer said "Nothing came up on the Mac's screen. ✗ Vinted: … tap Show again"."""
    _sign_in_wanted(db, "vinted")
    t = datetime.now(timezone.utc)
    humansteps.request_show(db, at=t)
    humansteps.take_show(db, ["vinted"], at=t)
    assert humansteps.confirm_show(db, at=t + timedelta(seconds=30)) is None      # still waiting for its window
    humansteps.clear(db, "vinted", "its page is unknown now", at=t + timedelta(seconds=50))
    text = humansteps.confirm_show(db, at=t + timedelta(seconds=55))              # answered at once, not at 90 s
    assert text == "✓ Vinted: already done — nothing more to do there."
    assert "Nothing came up" not in " ".join(said.ops) and "tap Show again" not in " ".join(said.ops)
    assert humansteps.confirm_show(db, at=t + timedelta(seconds=200)) is None     # one answer only


# ---------------------------------------------------------------- §3 row 6: the buttons

def test_the_buttons_work_like_the_words(db, said, monkeypatch, settings_override):
    s = settings_override(telegram={"enabled": True, "ops_chat_id": "555"})
    _sign_in_wanted(db, "vinted")
    _poster_up(db)
    toasts, sent = [], []

    class Bot:
        allowed_users = {77}

        def authorized(self, update):
            return False

        def answer_callback(self, cid, text=""):
            toasts.append(text)
            return True

        def send_message(self, text, buttons=None, reply_to=None):
            sent.append((text, reply_to))
    monkeypatch.setattr(approve, "ops_bot_for", lambda s_: Bot())
    tap = lambda data: approve.handle_update(s, db, Bot(), _update(60, data=data))   # noqa: E731
    assert tap("hs:show") == "ops: show" and toasts == ["Opening it on the Mac…"]
    assert humansteps._req(db)[0]["sites"] == ["vinted"] and humansteps._req(db)[0]["reply_to"] == 60
    assert tap("hs:later") == "ops: later"
    assert sent[-1][0].startswith("✓ No reminder about Vinted for 12 hours") and sent[-1][1] == 60
    assert json.loads(db.kv_get(humansteps.ASKS))["vinted"]["later"]


# ---------------------------------------------------------------- §3 rows 7–8: the backlog

def _takedown(db, iid, site="vinted"):
    db.conn.execute("INSERT INTO takedowns (id, item_id, marketplace, listing_url, title, status, fetched_at) VALUES "
                    "(?, ?, ?, ?, ?, 'pending', ?)", (f"t_{iid}", iid, site, "https://www.vinted.com/items/1",
                                                     "Lacoste Tee", datetime.now(timezone.utc).isoformat()))


def test_a_pending_take_down_on_a_paused_site_is_named_in_the_first_message_and_the_reminders(db, said):
    iid = db.add_item("b1", 1, ".")
    _takedown(db, iid)
    _sign_in_wanted(db, "vinted")
    assert "Held up there: 1 take-down (sold elsewhere — still for sale there)." in said.ops[-1]
    rec = humansteps.pending(db, "vinted")
    later = datetime.fromisoformat(rec["since"]) + timedelta(hours=12, minutes=1)
    assert humansteps.tick(db, at=later) == ["vinted"]
    assert "Held up there: 1 take-down" in said.ops[-1] and "Nothing is on the Mac's screen until you tap Show." in \
        said.ops[-1]
    assert said.kw[-1]["buttons"] == humansteps.BUTTONS


def test_the_reminder_names_every_site_waiting_in_one_message(db, said):
    _sign_in_wanted(db, "vinted", "poshmark")
    rec = humansteps.pending(db, "vinted")
    later = datetime.fromisoformat(rec["since"]) + timedelta(hours=12, minutes=1)
    n = len(said.ops)
    assert humansteps.tick(db, at=later) == ["poshmark", "vinted"]
    assert len(said.ops) == n + 1                                          # ONE reminder
    assert said.ops[-1].startswith(f"🔐 Reminder ({humansteps._clock(later)}): Poshmark and Vinted still want a "
                                   "person — Poshmark: a sign-in since ")
    assert "tap Show (or reply show) — it opens them all" in said.ops[-1]


def test_the_sign_in_clears_with_its_line_take_downs_first_then_one_backlog_done_line(db, said):
    iid, jid = db.add_item("b1", 1, "."), db.add_item("b1", 2, ".")
    _takedown(db, iid)
    db.upsert_listing(jid, "vinted", status="queued")
    _sign_in_wanted(db, "vinted")
    t = datetime.now(timezone.utc)
    humansteps.on_ext_event(db, {"event": "step_page", "site": "vinted", "page": "form", "url": "/items/new"}, at=t)
    line = said.ops[-1]
    assert line.startswith("✅ Vinted back — posting resumed, 1 item going up (its check cleared at ")
    assert line.endswith("First 1 take-down, then the rest.")
    assert humansteps.backlog_tick(db) == []                               # not through yet
    db.conn.execute("UPDATE takedowns SET status='done', done_at=? WHERE item_id=?",
                    ((t + timedelta(minutes=1)).isoformat(), iid))
    db.upsert_listing(jid, "vinted", status="posted", posted_at=(t + timedelta(minutes=3)).isoformat())
    assert humansteps.backlog_tick(db) == ["vinted"]
    assert said.ops[-1] == "✓ Vinted's backlog after the sign-in is done: 1 take-down, 1 item."
    assert humansteps.backlog_tick(db) == []                               # once


def test_the_quiet_tick_runs_every_two_minutes_and_its_signin_starts_only_the_poster():
    root = Path(__file__).resolve().parents[1]
    script = (root / "deploy" / "quiet.sh").read_text(encoding="utf-8")
    signin = script[script.index("do_signin() {"):script.index("do_start() {")]
    assert 'stop_one worker 150 "bin/thrift run"' in signin and 'start poster' in signin
    assert "start worker" not in signin and "start chrome" not in signin   # the poster opens its Chrome for them
    assert "    signin)" in script and "do_signin" in script[script.index("    signin)"):]


# ---------------------------------------------------------------- §2.6: the cause found in §1 (Chrome's update)

def test_the_extension_id_is_chromes_own_for_its_folder():
    """The key found live in the Thrift Chrome's registry for ~/thrift-agent/ext (2026-11-26)."""
    assert humansteps.extension_id("/Users/tatiana_sorokina/thrift-agent/ext") == "daelhjobjlkgfidohibnmhejnkgeadcf"


def _registry(tmp_path, entry, name="Secure Preferences"):
    ext = tmp_path / "ext"
    ext.mkdir(exist_ok=True)
    d = tmp_path / "profile" / "Default"
    d.mkdir(parents=True, exist_ok=True)
    eid = humansteps.extension_id(ext.resolve())
    (d / name).write_text(json.dumps({"extensions": {"settings": {eid: entry} if entry is not None else {}}}),
                          encoding="utf-8")
    return tmp_path / "profile", ext


def test_a_dropped_extension_is_read_from_the_thrift_chromes_own_registry(tmp_path):
    # live 2026-11-25 5:45 PM: only its service worker's bookkeeping left — no path, no location, no manifest
    stub = {"has_started_service_worker": True, "service_worker_registration_info": {"version": "0.1.0"}}
    assert humansteps.extension_installed(*_registry(tmp_path, stub)) is False
    assert humansteps.extension_installed(*_registry(tmp_path, None)) is False
    assert humansteps.extension_installed(*_registry(tmp_path, {"path": "/x/ext", "location": 4})) is True
    assert humansteps.extension_installed(tmp_path / "none", tmp_path / "ext") is None       # unknown: never "missing"


def test_show_for_vinted_with_the_extension_gone_answers_at_once_with_the_one_step(db, said, tmp_path, monkeypatch):
    _sign_in_wanted(db, "vinted")
    humansteps.ask(db, "show", reply_to=9)
    monkeypatch.setattr(runner, "extension_missing", lambda s: True)
    s = Settings({"paths": {"failed": str(tmp_path / "failed")}})
    ps = {"vinted": SimpleNamespace(driver="extension")}

    async def go():
        monkeypatch.setattr(bm, "read_token", lambda p: TOKEN)
        monkeypatch.setattr(bm, "token_path", lambda s_: tmp_path / "tok")
        b, task = await runner.open_bridge(Settings({"bridge": {"port": 0}, "paths": {"failed": str(tmp_path)}}),
                                           db, ps, watch=False)
        try:
            return b.shows_source()
        finally:
            await b.close()
    assert asyncio.run(go()) == []                                         # nothing sent to an extension that isn't there
    text = said.ops[-1]
    assert "✗ Vinted: couldn't open its sign-in window — the agent's extension isn't installed in the Thrift Chrome" in text
    assert text.endswith("Load unpacked → ⌘⇧G → ~/thrift-agent/ext → Select; then tap Show again.")
    assert said.kw[-1]["reply_to"] == 9


def test_a_step_soon_after_chrome_updated_itself_names_the_update(db, said, monkeypatch):
    when = datetime.now(timezone.utc) - timedelta(minutes=10)
    monkeypatch.setattr(humansteps, "chrome_update", lambda plist=None: ("158.0.8127.88", when))
    _sign_in_wanted(db, "vinted")
    assert "Likely cause: Google Chrome updated itself to 158.0.8127.88 on " in said.ops[-1]
    monkeypatch.setattr(humansteps, "chrome_update", lambda plist=None: ("158.0.8127.88", when - timedelta(days=4)))
    _sign_in_wanted(db, "depop")
    assert "Likely cause" not in said.ops[-1]                              # an old update is no cause
