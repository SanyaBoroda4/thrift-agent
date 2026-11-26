"""Telegram pings, to two places (WO29: a quiet group).

- The GROUP (TELEGRAM_CHAT_ID), where the owner answers: only the cards (sent by approve.py), "Posted ✓ …", and a few
  plain action-needed lines (battery low, the Mac slept while publishing, the iCloud inbox can't be read, ⏸, ⏭) —
  `group()` / `group_photo()`, called on purpose for those and nothing else.
- The OPS chat (TELEGRAM_OPS_CHAT_ID in .env, else telegram.ops_chat_id — the owner's private chat with the bot):
  everything else. `say()` / `photo()` go there, so a message nobody classified can never land in the group. It never
  falls back to the group: without an ops chat, or when Telegram refuses it (the owner hasn't sent the bot /start),
  the message is logged and dropped. An identical message (item and batch ids aside) goes once (WO37).
- Telegram out of reach (Alex, 2026-10-27: DNS, no network, a reset handshake — the request never left the Mac): the
  line is HELD (kv `telegram_held:<when>:<pid>`, 48 h, 30 at most) and sent, marked "held back since …", as soon as a
  call to Telegram works again (`flush_held`: after a good long poll, after any line that went out). A line that went
  out and got no answer may have been delivered: never sent again, never held (WO37).

No-op (prints) when disabled, so dev on Windows needs no bot. Never raises: by the time we ping, the DB row is
already written, so a Telegram outage must not fail a batch (via _guard) or crash the poster loop. The worst case is a
missed message, which goes to stderr instead."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TextIO

import httpx  # noqa: F401 — the tests' guard patches httpx.post through this module

from thrift_agent.config import Settings, settings

OPS_SENT = "ops_sent"            # kv: {message signature: when it last went to the ops chat}
OPS_DOWN = "ops_down_until"      # kv: after a failed send, the ops chat is left alone until then
REPEAT_EVERY = timedelta(days=30)   # WO37: one message per problem per item, never repeated (was: once a day)
DOWN_FOR = timedelta(minutes=10)
_IDS = re.compile(r"\b[ib]_\d{6}_[0-9a-f]{6}\b")
HELD = "telegram_held:"           # kv prefix: one held line per key, "<when>:<pid>" → {"chat", "text", "at"}
HELD_MAX = 30
HELD_FOR = timedelta(hours=48)


def _print(text: str, file: TextIO | None = None) -> None:
    """print() that survives a cp1252 console (Git Bash, `thrift run > log.txt`, PyCharm without PYTHONIOENCODING).

    Every ping carries an emoji or an arrow. A UnicodeEncodeError here would surface *after* the DB row was written,
    so _guard would flip a healthy batch to 'failed' and then crash again on its own notify.say."""
    out = file or sys.stdout                      # resolved at call time: pytest's capsys swaps sys.stdout
    try:
        print(text, file=out)
    except UnicodeEncodeError:
        enc = getattr(out, "encoding", None) or "ascii"
        try:
            safe = text.encode(enc, "replace").decode(enc)
        except (LookupError, UnicodeError):
            safe = text.encode("ascii", "replace").decode("ascii")
        print(safe, file=out)


def _enabled() -> tuple[bool, str, str]:
    """(on, token, the group's chat id)."""
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN", ""), os.getenv("TELEGRAM_CHAT_ID", "")
    return bool(settings().get("telegram.enabled") and tok and chat), tok, chat


def ops_chat(s: Settings | None = None) -> str | None:
    """The ops chat's id: TELEGRAM_OPS_CHAT_ID, else telegram.ops_chat_id (private settings); None when there is none
    — or when it is the group's own id: the group never gets ops messages."""
    s = s or settings()
    chat = str(os.getenv("TELEGRAM_OPS_CHAT_ID") or s.get("telegram.ops_chat_id") or "").strip()
    if not chat or chat == os.getenv("TELEGRAM_CHAT_ID", "").strip():
        return None
    return chat


def _ops_enabled() -> tuple[bool, str, str | None]:
    tok, chat = os.getenv("TELEGRAM_BOT_TOKEN", ""), ops_chat()
    return bool(settings().get("telegram.enabled") and tok and chat), tok, chat


def check(s: Settings) -> None:
    """Fail fast at prod startup. With telegram.enabled and a blank .env every ping silently degrades to a print
    in the launchd log, and the seller never hears that a batch needs an answer."""
    if not s.get("telegram.enabled"):
        return
    missing = [k for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "TELEGRAM_ALLOWED_USER_IDS") if not os.getenv(k)]
    if missing:
        raise RuntimeError(f"telegram.enabled is true but {' / '.join(missing)} not set in .env — the seller would "
                           "never get a ping, or nobody could approve (run `thrift telegram setup` for the ids)")


def _send(tok: str, method: str, **kw) -> str:
    """One call through the Telegram link (`telegram.post`: retried while it never left the Mac, by a known address
    while DNS fails). "sent"; "maybe" — it went out and no answer came: never again; "not_sent" — it never left the
    Mac: hold it; "refused" — Telegram answered no. WO69: `step` — a human step's own line (its confirmation, its ✅),
    let through in the quiet hours while the owner's "signin now" holds (telegram.post `quiet_ok`)."""
    from thrift_agent import telegram
    try:
        r = telegram.post(tok, method, data=kw.get("data"), files=kw.get("files"), timeout=kw.get("timeout", 20),
                          **({"quiet_ok": True} if kw.get("step") else {}))
        r.raise_for_status()
        if kw.get("out") is not None:                       # WO69: the sent message's id, for the caller
            try:
                kw["out"]["message_id"] = (r.json().get("result") or {}).get("message_id")
            except Exception:  # noqa: BLE001 — the id is a help, never a reason to call it unsent
                pass
        return "sent"
    except Exception as e:  # noqa: BLE001 - notifications are best-effort
        name = type(e).__name__
        kind = "not_sent" if name in telegram.NOT_SENT else "maybe" if name in telegram.MAYBE_SENT else "refused"
        _print(f"[notify] {method} failed: {name}: {e}" + (" — held until Telegram answers" if kind == "not_sent"
                                                           else ""), file=sys.stderr)
        return kind


def _clock(at: str) -> str:
    t = datetime.fromisoformat(at).astimezone()
    hm = t.strftime("%I:%M %p").lstrip("0")
    return hm if t.date() == datetime.now().astimezone().date() else f"{t.strftime('%b')} {t.day}, {hm}"


def hold(db, chat: str, text: str, why: str = "") -> bool:
    """Keep a line Telegram couldn't be reached for (`chat`: "ops" | "group"); sent by flush_held. One kv row per
    line, so the worker and the poster never overwrite each other's."""
    if db is None:
        return False
    now = datetime.now(timezone.utc)
    rows = db.conn.execute("SELECT key FROM kv WHERE key LIKE ? ORDER BY key", (HELD + "%",)).fetchall()
    for (key,) in rows[:max(0, len(rows) - HELD_MAX + 1)]:     # the oldest go first when 30 wait already
        db.conn.execute("DELETE FROM kv WHERE key=?", (key,))
        db.log(None, "telegram_held_dropped", {"key": key, "why": "more than 30 held"})
    key = f"{HELD}{now.isoformat(timespec='microseconds')}:{os.getpid()}"
    from thrift_agent import telegram
    quiet = telegram.quiet_now()                       # WO54 §3: held for the quiet hours, not for a lost link
    db.kv_set(key, json.dumps({"chat": chat, "text": text, "at": now.isoformat(timespec="seconds"),
                               **({"quiet": True} if quiet else {})}))
    db.log(None, "telegram_held", {"chat": chat, "why": ("quiet hours" if quiet else why)[:120], "text": text[:120]})
    return True


def held(db) -> int:
    return 0 if db is None else int(db.conn.execute("SELECT count(*) FROM kv WHERE key LIKE ?", (HELD + "%",))
                                    .fetchone()[0])


def flush_held(db=None) -> int:
    """Send the held lines, oldest first, while Telegram takes them; each is claimed (its row deleted) before it is
    sent, so two processes never send one twice; one that still can't go is put back and the rest wait. Older than
    48 h: dropped (logged). Returns how many went."""
    db = db if db is not None else _db()
    if db is None:
        return 0
    from thrift_agent import telegram
    if telegram.quiet_now():                           # WO54 §3: nothing is sent (or re-sent) in the quiet hours
        return 0
    went = 0
    rows = db.conn.execute("SELECT key, value FROM kv WHERE key LIKE ? ORDER BY key", (HELD + "%",)).fetchall()
    for key, value in rows:
        if db.conn.execute("DELETE FROM kv WHERE key=?", (key,)).rowcount != 1:
            continue                                   # the other process took it
        h = json.loads(value or "{}")
        at = h.get("at") or datetime.now(timezone.utc).isoformat(timespec="seconds")
        if datetime.now(timezone.utc) - datetime.fromisoformat(at) > HELD_FOR:
            db.log(None, "telegram_held_dropped", {"key": key, "why": "older than 48 h",
                                                   "text": str(h.get("text"))[:120]})
            continue
        ok, tok, chat = _ops_enabled() if h.get("chat") == "ops" else _enabled()
        if not ok:
            continue
        text = (f"{h.get('text')}\n\n(held back since {_clock(at)}: "
                + ("the quiet hours)" if h.get("quiet") else "Telegram couldn't be reached)"))
        res = _send(tok, "sendMessage", timeout=20,
                    data={"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True})
        if res == "not_sent":
            db.kv_set(key, value)                      # still out of reach: back in line, the rest wait too
            break
        went += 1
        db.log(None, "telegram_held_sent", {"chat": h.get("chat"), "result": res, "held_since": at})
    return went


# ---------- the group: on purpose only ----------

def group(text: str) -> None:
    """A message for the group (WO29): "Posted ✓ …" or a plain action-needed line. Nothing else."""
    if _later(group, text):
        return
    ok, tok, chat = _enabled()
    if not ok:
        _print(f"[notify] {text}")
        return
    res = _send(tok, "sendMessage", timeout=20,
                data={"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True})
    if res == "not_sent":
        hold(_db(), "group", text, "sendMessage not sent")
    elif res == "sent":
        flush_held()


def group_photo(path: Path, caption: str) -> None:
    if _later(group_photo, path, caption):
        return
    ok, tok, chat = _enabled()
    if not ok:
        _print(f"[notify] {caption}  ({path})")
        return
    if not Path(path).is_file():
        group(caption)
        return
    try:
        photo = (Path(path).name, Path(path).read_bytes())      # bytes: a retry sends the whole picture again
    except OSError:
        group(caption)
        return
    if _send(tok, "sendPhoto", timeout=60, data={"chat_id": chat, "caption": caption[:1000]},
             files={"photo": photo}) == "not_sent":
        hold(_db(), "group", f"{caption}\n(its picture couldn't be sent)", "sendPhoto not sent")


# ---------- the ops chat: everything else ----------

_LOCAL = threading.local()


def _db():
    """This thread's own connection for notify's bookkeeping, opened once (2026-10-27: a new one per line ran the
    schema and the migrations each time — writes that waited on the caller's lock)."""
    try:
        path = str(settings().path("db"))
        cached = getattr(_LOCAL, "db", None)
        if cached is not None and cached[0] == path:
            return cached[1]
        from thrift_agent.db import DB
        db = DB(Path(path))
        _LOCAL.db = (path, db)
        return db
    except Exception:  # noqa: BLE001 - no DB here (a bare CLI): no once-a-day, no back-off
        return None


def _later(fn, *args, **kw) -> bool:
    """Inside a write transaction nothing goes out now (it would hold the database through a second connection and
    the network — 'database is locked', live 2026-10-27): the line waits for the commit. True when deferred."""
    from thrift_agent import db as db_mod
    if not db_mod.in_transaction():
        return False
    db_mod.after_commit(lambda: fn(*args, **kw))
    return True


def signature(text: str) -> str:
    """Identical messages are identical apart from the item / batch they name."""
    return _IDS.sub("<id>", text)


def ops_down(db) -> bool:
    """The ops chat failed a little while ago (the owner hasn't sent the bot /start yet): leave it alone."""
    until = db.kv_get(OPS_DOWN) if db is not None else None
    return bool(until) and datetime.now(timezone.utc) < datetime.fromisoformat(until)


def mark_ops_down(db, why: str) -> None:
    if db is None:
        return
    db.kv_set(OPS_DOWN, (datetime.now(timezone.utc) + DOWN_FOR).isoformat(timespec="seconds"))
    db.log(None, "ops_chat_down", why)


def _repeat(db, text: str) -> bool:
    """True when the same message already went to the ops chat (WO37: never twice — kept 30 days); else records it
    now."""
    if db is None:
        return False
    sig, now = signature(text), datetime.now(timezone.utc)
    sent = json.loads(db.kv_get(OPS_SENT) or "{}")
    if (last := sent.get(sig)) and now - datetime.fromisoformat(last) < REPEAT_EVERY:
        return True
    sent = {k: v for k, v in sent.items() if now - datetime.fromisoformat(v) < REPEAT_EVERY}
    sent[sig] = now.isoformat(timespec="seconds")
    db.kv_set(OPS_SENT, json.dumps(sent))
    return False


def _extras(buttons=None, reply_to=None) -> dict:
    """WO69: a line's buttons (rows of {"text", "callback_data"}) and the message it answers."""
    out = {}
    if buttons:
        out["reply_markup"] = json.dumps({"inline_keyboard": buttons})
    if reply_to:
        out.update(reply_to_message_id=int(reply_to), allow_sending_without_reply="true")
    return out


def ops(text: str, *, once: bool = True, buttons=None, reply_to=None, step: bool = False, out=None) -> bool:
    """A message for the ops chat; True when it went out. Held when Telegram can't be reached (sent later); logged
    and dropped when there is no ops chat or it refused us — never sent to the group. WO69: `buttons`, `reply_to`;
    `step` — a human step's line, sent in the quiet hours while the owner's "signin now" holds; `out` (a dict) gets
    the sent message's id."""
    if _later(ops, text, once=once, buttons=buttons, reply_to=reply_to, step=step, out=out):
        return True
    ok, tok, chat = _ops_enabled()
    if not ok:
        _print(f"[ops] {text}")
        return False
    db = _db()
    if once and _repeat(db, text):
        return False
    if ops_down(db):
        _print(f"[ops] (ops chat unreachable, dropped) {text}", file=sys.stderr)
        return False
    res = _send(tok, "sendMessage", timeout=20, step=step, out=out,
                data={"chat_id": chat, "text": text[:4000], "disable_web_page_preview": True,
                      **_extras(buttons, reply_to)})
    if res == "not_sent":
        hold(db, "ops", text, "sendMessage not sent")
        return False
    if res == "refused":
        mark_ops_down(db, "sendMessage failed")
        return False
    if res == "sent":
        flush_held(db)
    return True


def ops_photo(path: Path, caption: str, *, buttons=None, reply_to=None, step: bool = False, out=None) -> bool:
    if _later(ops_photo, path, caption, buttons=buttons, reply_to=reply_to, step=step, out=out):
        return True
    ok, tok, chat = _ops_enabled()
    if not ok:
        _print(f"[ops] {caption}  ({path})")
        return False
    if not Path(path).is_file() or Path(path).suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        # e.g. the screenshot itself failed. WO57: evidence that is no picture (eBay's API has no page: a JSON file),
        # or none at all — the line alone, never a file Telegram would refuse as a photo
        if str(path) in ("", ".") or Path(path).is_file():
            return ops(caption, buttons=buttons, reply_to=reply_to, step=step, out=out)
        return ops(f"{caption}\n(no image: {path})", buttons=buttons, reply_to=reply_to, step=step, out=out)
    db = _db()
    if _repeat(db, caption) or ops_down(db):
        return False
    try:
        photo = (Path(path).name, Path(path).read_bytes())      # bytes: a retry sends the whole picture again
    except OSError as e:
        return ops(f"{caption}\n(could not read image {path}: {e})", once=False)
    res = _send(tok, "sendPhoto", timeout=60, step=step, out=out,
                data={"chat_id": chat, "caption": caption[:1000], **_extras(buttons, reply_to)},
                files={"photo": photo})
    if res == "not_sent":
        hold(db, "ops", f"{caption}\n(its picture couldn't be sent)", "sendPhoto not sent")
        return False
    if res == "refused":
        mark_ops_down(db, "sendPhoto failed")
        return False
    return True


def say(text: str) -> None:
    """The default: the ops chat (WO29). For the group, call group() on purpose."""
    ops(text)


def photo(path: Path, caption: str) -> None:
    ops_photo(path, caption)
