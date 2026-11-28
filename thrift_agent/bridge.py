"""The extension bridge (WO32): a local HTTP + WebSocket server inside the poster process, on 127.0.0.1:8765 only, that
hands Vinted and Depop jobs to the Thrift Chrome extension (ext/) running in the seller's own, normally opened Chrome —
no DevTools connection, no automation flags.

- Token-checked (~/thrift/var/ext_token, made at deploy): the WebSocket's first message, the X-Thrift-Token header on
  HTTP. A WebSocket must come from an extension origin (chrome-extension://…), a request must name 127.0.0.1 / localhost
  as its host.
- `ws://127.0.0.1:8765/ext`: hello {token} → welcome {ext_hash}; jobs pushed {"type": "job", "job": {…}}; the
  extension's events {"type": "event", "event": "step|screenshot|ready|result|error", "job_id", …}; the go-ahead of a
  filled form {"type": "submit"|"cancel", "job_id"}. The extension's own events, about no job (WO54: "tidied"
  {closed, kept, why} — its tab tidy), are kept in `ext_events` and handed to `on_ext_event` (`ext_event_logger`:
  an `ext_tidied` events row).
- `GET /jobs/next` the same job object (the extension's alarm, while its socket is down); `POST /events` an event, its
  answer the job's commands; `GET /photos/<item>/<n>.jpg` the item's photos (already rotated and resized, the cover
  first), with Access-Control-Allow-Origin only for https://www.vinted.com and https://www.depop.com; `GET /health`.
- One job at a time PER SITE (WO33: a Depop job and a Vinted job run together, each in its site's window of the
  Thrift Chrome); a job's photos are served under its site and item. Screenshots and the page's HTML are written
  next to the job's evidence path (<shot>-<label>.png / .html). A job's steps and progress ("tab opened", "photos 6/6",
  "category ✓") reach its listener as they happen (WO32b: the CLI prints them). A job lasts 3 minutes at most.
- The pace (WO32b, `ext.pace`): "fast" (the default) fills each field in one go and waits only for the page; "human"
  types in chunks with a person's pauses.
- Why no extension is there (WO32b): it never knocked (no Chrome, or the extension off), it knocked with a token the
  bridge refused, or the port belongs to another process (BridgeError at the start).
- WO54 §4, the Thrift Chrome on demand (live 2026-11-09: left open since 1 AM, 9.6 GB in 51 pages on her 8 GB laptop,
  two of them burning a core each): it is not her browser and runs only while there is work for its extension. A job
  submitted while no extension is connected asks for it (`want` → `waker`: `services.sh start chrome`, in a thread) and
  waits for its pickup (PICKUP_TIMEOUT; the extension connects within seconds of the Chrome's start). With nothing
  queued or in hand for IDLE_QUIT (10 minutes) the watch quits it (`quit_chrome`: SIGTERM to that launchd job's own
  pid) — not while the owner looks at one of its windows, nor while a page waits there for her (a login, a CAPTCHA,
  a check), and at once when the Mac is short of memory (`squeeze`). A Chrome quit on purpose is no "missing
  extension": no start, no restart, no line until work comes again. `available()` — what the site workers ask — is
  True while it is connected or can be woken.
- The watch, for work that waits (WO49's lid-open clock): no extension WAKE_AGAIN (2 min) after the Chrome was asked
  for → asked again; after 5 → restarted; after 10 → one ops line per window.
- WO56, human steps (thrift_agent.humansteps): the pending ones (`steps_source`) go to the extension as {"type":
  "steps", "steps": {site: {label, kind, since}}} — on a change, after each hello, every STEPS_RESEND — and it holds
  each one's page (its own window, titled "<Site> — human step", never tidied) and reads it every 10 s ("step_page"
  events, job-less: `on_ext_event`). While one is pending the Thrift Chrome is never quit. The owner's "show"
  (`shows_source`) → {"type": "show", "site", "ms"}: that window to the front for 5 minutes (no extension: the Chrome
  is asked for and the show waits for its hello). A job whose page waits out a "Just a moment" (its progress event
  `challenge: "waiting"`) gets CHALLENGE_EXTRA more time. A stop page's screenshot of a job with no evidence path of
  its own is kept in `shots_dir` (the human step's one message carries it).

Python's standard library only (asyncio streams, an RFC 6455 handshake and frames)."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import struct
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

from thrift_agent.config import ROOT

HOST, PORT = "127.0.0.1", 8765
EXT_DIR = ROOT / "ext"
EXT_FILES = ("manifest.json", "background.js", "content/common.js", "content/vinted.js", "content/depop.js",
             "selectors.json", "options.html", "options.js", "idle.html", "idle.js")   # = background.js FILES
SITE_ORIGINS = ("https://www.vinted.com", "https://www.depop.com")
JOB_TIMEOUT = 180.0          # a job's whole life before its go-ahead (WO32b): 3 minutes
PICKUP_TIMEOUT = 150.0       # no extension took the job (it reconnects within 5 s, polls every 30 s): nothing opened
SEEN_FRESH = 90.0            # an HTTP poll this recent counts as connected
WAKE_AGAIN = 120.0           # the watch: work waiting, no extension this long after the Chrome was asked for → again
RESTART_CHROME_AFTER = 300.0  # WO49: ... still nothing → the Thrift Chrome restarted (running, its extension asleep)
SAY_AFTER = 600.0            # ... still nothing → one ops line (WO49: 10 minutes, was 5)
WAKE_GIVE_UP = 180.0         # WO54 §4: ... past this the sites take no job (available() False) until it connects
IDLE_QUIT = 600.0            # WO54 §4: nothing queued, in hand or ended for this long → the Thrift Chrome quits
OWNER_KEEP = 600.0           # ... never while one of its windows had her focus this recently (she may be logging in)
LEFT_KEEP = 6 * 3600.0       # ... nor while a page waits there for her (login / CAPTCHA / check), this long at most
OWNER_PAGES = ("login", "captcha", "verify")    # the pages only she can act on, in that Chrome (a block passes by itself)
WATCH_EVERY = 15.0           # the watch's tick
MAX_BODY = 40 * 1024 * 1024  # a screenshot with the page's HTML fits easily
DRAIN = 90.0                 # a job called off: the next one waits this long at most for the extension to let it go
NO_WORD = 180.0              # Alex, 2026-11-28: a job taken (or taken again) that says nothing this long is ended as
#                              "not taken" and frees its site (live: a frozen Thrift Chrome after the Mac's wake held a
#                              Vinted and a Depop job for an hour — a sale's take-downs, the relists, the sweeps all refused)
FROZEN_STRIKES = 2           # ... the second such job in a row (or a refusal naming one) → the Thrift Chrome restarted
FROZEN_AGAIN = 600.0         # ... never restarted for that more often than this
NOT_TAKEN = ("the extension took the job but said nothing about it in 3 min — ended as not taken (nothing was "
             "opened)")
RELOAD_HOLD = 5.0            # an extension told of new files reloads at once: no job for its socket meanwhile (WO56b:
#                              5 s, not 2 — a Chrome cold-started beside Poshmark's on a busy 8 GB Mac answers slowly)
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FINAL = ("result", "error")
# WO54: the extension's own events (no job) the poster records — background.js tidyTabs; WO56: a human step's held page
# read every 10 s (step_page), its window shown (step_shown), a "Just a moment" that passed by itself (challenge)
EXT_EVENTS = ("tidied", "step_page", "step_shown", "challenge")
STEPS_RESEND = 300.0         # WO56: the pending human steps told again this often (a restarted worker, a lost message)
SHOW_FOR = 900.0             # ... "show": the step's window in front this long at most (then minimized; WO69: 15 min,
#                              and longer while it has her focus)
SHOW_KEEP = 600.0            # ... a show asked while no extension was there waits this long for its hello
CHALLENGE_EXTRA = 130.0      # ... a job whose page waits out a "Just a moment" (2 min at most) gets this much more time
STOP_LABELS = ("login", "block", "captcha", "verify", "challenge")    # stop pages' screenshots (kept for every job)
MISSING_LINE = ("🧩 The Thrift Chrome extension hasn't checked in for 10 minutes since the agent opened the Thrift Chrome "
                "for work (it was restarted once), so Depop and Vinted are waiting. On the Mac: is the extension "
                "loaded at chrome://extensions in the Thrift Chrome, its token saved in its options? "
                "(bash ~/thrift-agent/deploy/services.sh status; ~/thrift/logs/chrome-cross.err)")


class BridgeError(Exception):
    """The bridge can't run (the port is taken: another poster has it) or can't take a job."""


def token_path(s) -> Path:
    raw = s.get("bridge.token_file") or "~/thrift/var/ext_token"
    return Path(os.path.expanduser(str(raw)))


def read_token(path: Path) -> str:
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError:
        raise BridgeError(f"no extension token at {path} (deploy/mac_setup.sh makes it)") from None
    if len(token) < 16:
        raise BridgeError(f"the extension token at {path} is too short")
    return token


def new_token() -> str:
    return secrets.token_urlsafe(32)


HASH_SALT = b"wo56-reload-2\n"     # WO56b: background.js changed (the reload race): every loaded copy reloads


def files_hash(ext_dir: Path = EXT_DIR) -> str:
    """The extension's files as background.js hashes them: the path, a newline, the bytes, a newline, in FILES order."""
    h = hashlib.sha256()
    h.update(HASH_SALT)                  # WO52: changed once to make every loaded copy reload (see background.js)
    for name in EXT_FILES:
        h.update(f"{name}\n".encode())
        try:
            h.update((ext_dir / name).read_bytes())
        except OSError:
            pass
        h.update(b"\n")
    return h.hexdigest()


def ext_event_row(ev: dict) -> tuple[str, dict] | None:
    """The events row for one of the extension's own events: "tidied" → ("ext_tidied", {"closed", "kept", "tabs",
    "why"}) — the tab tidy's proof (WO54; background.js tidyTabs, every 30 min with no job: the pages it closed, the
    agent's pages it kept, all the tabs of the Thrift Chrome, what each closed page was). WO56b: "rehanded" (the
    bridge's own note: a job lost with a reloaded copy of the extension, handed again) → ("ext_job_rehanded", {"site",
    "mode", "job"}). None for anything else."""
    if ev.get("event") == "rehanded":
        return "ext_job_rehanded", {k: str(ev.get(k) or "")[:80] for k in ("site", "mode", "job")}
    if ev.get("event") == "not_taken":                  # 2026-11-28: the bridge ended a job its extension never spoke of
        return "ext_job_not_taken", {k: str(ev.get(k) or "")[:80] for k in ("site", "mode", "job")}
    if ev.get("event") == "frozen":                     # ... and restarted the Thrift Chrome for it
        return "thrift_chrome_frozen", {"why": str(ev.get("why") or "")[:300]}
    if ev.get("event") != "tidied":
        return None

    def count(v):
        try:
            return int(v)
        except (TypeError, ValueError):
            return None
    why = ev.get("why")
    if isinstance(why, dict):
        why = {str(k)[:40]: count(v) for k, v in list(why.items())[:10]}
    elif why is not None:
        why = str(why)[:200]
    return "ext_tidied", {"closed": count(ev.get("closed")) or 0, "kept": count(ev.get("kept")),
                          "tabs": count(ev.get("tabs")), "why": why}


def ext_event_logger(db):
    """`Bridge.on_ext_event` for a poster with a database: each of the extension's own events as an events row."""
    def log(ev: dict) -> None:
        row = ext_event_row(ev)
        if row is not None:
            db.log(None, *row)
    return log


# ---------------------------------------------------------------- one job

@dataclass
class Job:
    id: str
    site: str
    mode: str
    payload: dict
    shot: Path | None = None              # the evidence path: screenshots go next to it
    created: float = field(default_factory=time.monotonic)
    handed: float | None = None           # when the extension took it
    done: bool = False
    dropped: float | None = None          # when the driver gave up on it
    clicked: bool = False                 # the go-ahead was sent: from here on the listing may be live
    cancelled: bool = False               # its cancel was sent (once is enough)
    extra: float = 0.0                    # WO56: more time — its page waited out a "Just a moment" (CHALLENGE_EXTRA)
    sock: object | None = None            # the socket it was pushed to: its go-ahead goes there first
    heard: float | None = None            # WO56b: when the extension last said anything about it (never: maybe lost)
    silent: bool = False                  # 2026-11-28: ended by the bridge — taken, never a word in NO_WORD
    steps: list[dict] = field(default_factory=list)
    shots: list[dict] = field(default_factory=list)
    final: dict | None = None
    commands: list[dict] = field(default_factory=list)    # not yet delivered over HTTP
    listener: object | None = None        # called with each step / progress event as it comes (the CLI's progress)
    _events: asyncio.Queue = field(default_factory=asyncio.Queue)

    def message(self) -> dict:
        return {"job_id": self.id, "site": self.site, "mode": self.mode, **self.payload}

    async def wait(self, kinds: tuple[str, ...], timeout: float) -> dict:
        """The next event of these kinds (steps and screenshots are recorded on the way). TimeoutError past `timeout`."""
        deadline = time.monotonic() + timeout
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError
            ev = await asyncio.wait_for(self._events.get(), left)
            if ev.get("event") in kinds:
                return ev


class Bridge:
    """The server. `submit()` queues a job and returns it; the driver waits on its events and sends its go-ahead."""

    def __init__(self, token: str, host: str = HOST, port: int = PORT, ext_dir: Path = EXT_DIR,
                 pace: str | float = "fast", ws_enabled: bool = True):
        self.token, self.host, self.port, self.ext_dir = token, host, port, ext_dir
        self.pace = pace                    # "fast" | "human" (a number: human pauses scaled — the tests)
        self.ws_enabled = ws_enabled        # tests turn the socket off to prove the alarm's poll
        self.server: asyncio.AbstractServer | None = None
        self.jobs: dict[str, Job] = {}
        self.queue: deque[Job] = deque()
        self.sockets: set[_Socket] = set()
        self.photos: dict[str, list[Path]] = {}
        self.started = time.monotonic()
        self.last_seen: float | None = None     # the extension's last authenticated contact
        self.last_polled: float | None = None   # ... over HTTP (its alarm's poll while its socket is down)
        self.chrome_started: float | None = None
        self.chrome_restarted: float | None = None
        self.said_missing = False
        self.window_back: float | None = self.started     # WO49: since when the lid is open (the watch's clock)
        self.knocks = 0                         # WebSocket hellos and token-carrying requests, accepted or not
        self.refused = 0                        # ... of them with a token that isn't ours
        self.log: list[str] = []
        self.ext_hash = files_hash(ext_dir)     # what the extension was told; a deploy that changes ext/ is re-announced
        # WO52 §2: the forms that heal themselves — per site, the driver's answer to a page's "ask" (sync, run in a
        # thread: a model call), the selectors learned before (sent with every job) and what to do with a new one
        self.askers: dict[str, object] = {}
        self.learned_for = None                 # (site) -> {field: [selectors]}
        self.on_learned = None                  # (site, event) -> None
        # WO54 §4: the Thrift Chrome on demand — asked for by work, quit when idle (see the module)
        self.waker = None                       # (why) -> anything: start the Thrift Chrome (run in a thread); None: the
        #                                         CLI on the dev machine, the tests — the old way, connected() only
        self.on_change = None                   # (kind, detail) -> None: "thrift_chrome_started" / "_quit", in the loop
        self.last_work = self.started           # the last job queued, handed, heard from or ended (the idle clock)
        self.wanted_at: float | None = None     # work waiting since then with no extension connected
        self.woke_at: float | None = None       # the Thrift Chrome last asked to start
        self.quit_at: float | None = None       # ... last quit on purpose (idle, memory)
        self.quitting = False                   # a quit in progress: no job is handed meanwhile
        self.wake_after_quit = False            # work came while it quit: asked for again once it is gone
        self.connected_at: float | None = None  # an extension last said hello
        self.lost_mid_job: float | None = None  # its socket went away with a job in hand, not by our quit
        self.owner_at: float | None = None      # its pings: one of its windows had the owner's focus
        self.left_for_owner: dict[str, tuple[str, float]] = {}   # site → (page, since): a page only she can act on
        self.ext_tabs: int | None = None        # its pings: how many tabs and windows it holds (thrift doctor)
        self.ext_windows: int | None = None
        # WO54 (left from WO53: the tab tidy couldn't be proven from the logs — renderers went 82 → 40 and no line said
        # why): the extension's own events, about no job ("tidied" {closed, kept, why}), kept here and handed to
        # `on_ext_event` (the poster: an events row, `ext_event_logger`)
        self.ext_events: deque[dict] = deque(maxlen=50)
        self.on_ext_event = None                # (event) -> None
        # WO56: human steps — the pending ones (from the poster: humansteps.for_bridge) the extension holds, the owner's
        # "show" asks (humansteps.take_show), a show waiting for an extension, where a stop page's picture is kept
        self.steps: dict[str, dict] = {}
        self.steps_source = None                # () -> {site: {"label", "kind", "since"}}
        self.shows_source = None                # () -> [site]
        self.steps_sent_at: float | None = None
        self.pending_shows: dict[str, float] = {}
        self.show_places: dict[str, tuple[int, int]] = {}   # WO69: a show waiting for its extension: its place
        self.shots_dir: Path | None = None
        # 2026-11-28 (Alex): a frozen extension — jobs taken and never spoken of (NO_WORD), or refused as "busy" for one
        # of those: two in a row → the Thrift Chrome restarted (at most once per FROZEN_AGAIN)
        self.strikes: dict[str, int] = {}       # per site: a site's ghost job freezes that site's part
        self.frozen_why: str | None = None
        self.frozen_restart_at: float | None = None
        self.restart_why: str | None = None     # why the restart_chrome() in progress is made (the poster's own reads it)

    # ------------------------------------------------------------ lifecycle

    async def start(self) -> Bridge:
        try:
            self.server = await asyncio.start_server(self._client, self.host, self.port)
        except OSError as e:
            raise BridgeError(f"port {self.host}:{self.port} is taken ({e.strerror or e}): is the poster service "
                              "running? Stop it first: bash deploy/services.sh stop poster") from None
        if not self.port:
            self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def close(self) -> None:
        for sock in list(self.sockets):
            sock.close()
        if self.server is not None:
            self.server.close()
            try:
                await asyncio.wait_for(self.server.wait_closed(), 3)
            except (TimeoutError, asyncio.TimeoutError):
                pass
            self.server = None

    async def __aenter__(self) -> Bridge:
        return await self.start()

    async def __aexit__(self, *exc) -> None:
        await self.close()

    @property
    def base(self) -> str:
        return f"http://{self.host}:{self.port}"

    def connected(self) -> bool:
        """An extension is there: its socket is open, or it polled within the last 90 s."""
        if any(s.ready for s in self.sockets):
            return True
        return self.last_seen is not None and time.monotonic() - self.last_seen < SEEN_FRESH

    # ------------------------------------------------------------ WO54 §4: the Thrift Chrome on demand

    def available(self) -> bool:
        """The extension can take a job now: connected — or the Thrift Chrome asleep (not started yet, or quit when
        idle) and this bridge able to start it: the job asks for it and waits for its pickup. Not with a token the
        bridge refused (only the owner can fix that), nor once work has waited WAKE_GIVE_UP for a Chrome that was asked
        for and never connected (its rows wait; the watch restarts it, then says so)."""
        if self.connected():
            return True
        if self.waker is None or self.refused:
            return False
        return self.wanted_at is None or time.monotonic() - self.wanted_at < WAKE_GIVE_UP

    def link(self) -> str:
        """The extension's state in one word (kv `ext_link`, thrift doctor): "connected" | "refused" (its token) |
        "waking" (asked for, on its way) | "missing" (asked for, not come) | "asleep" (quit when idle, or not
        started yet: it opens for the next job)."""
        if self.connected():
            return "connected"
        if self.refused:
            return "refused"
        if self.wanted_at is not None:
            return "waking" if self.available() else "missing"
        return "asleep" if self.waker is not None else "missing"

    def owner_using(self, now: float | None = None) -> bool:
        """One of the Thrift Chrome's windows had the owner's focus within OWNER_KEEP (its pings say so)."""
        now = time.monotonic() if now is None else now
        return self.owner_at is not None and now - self.owner_at < OWNER_KEEP

    def want(self, why: str = "a job") -> bool:
        """Work for the extension: the idle clock starts again, and a Thrift Chrome that isn't there is asked for (once
        per WAKE_AGAIN — the watch asks again for work still waiting). True when it was asked now."""
        now = time.monotonic()
        self.last_work = now
        if any(s.ready for s in self.sockets) or (self.last_polled is not None and now - self.last_polled < SEEN_FRESH):
            return False                          # there now (its socket, or its alarm's polls) — not a socket that
        #                                           closed a moment ago, which connected() still counts for 90 s
        if self.wanted_at is None:
            self.wanted_at = now
        if self.waker is None or (self.woke_at is not None and now - self.woke_at < WAKE_AGAIN):
            return False
        self._wake(why)
        return True

    def _wake(self, why: str) -> None:
        self.woke_at = time.monotonic()
        if self.quitting:                     # still shutting down: a start now would hand its arguments to the dying one
            self.wake_after_quit = True
            return
        self._background(self.waker, why, lambda out: self._note("thrift_chrome_started",
                                                                  {"why": why, "on_demand": True, "out": out}))

    def quit_reason(self, now: float, squeeze=None) -> str | None:
        """Why the Thrift Chrome should quit now, else None: nothing queued or in hand (nor called off and not yet let
        go), the owner not at one of its windows, no page waiting there for her — then at once when memory is short
        (`squeeze()` gives why), or after IDLE_QUIT without work."""
        if self._busy() or any(not j.done for j in self.queue):
            self.last_work = now
            return None
        if self.owner_using(now):
            return None
        if self.steps:                            # WO56: a human step pending — its page held there, whatever the wait
            return None
        if any(now - since < LEFT_KEEP for _page, since in self.left_for_owner.values()):
            return None
        tight = None
        if squeeze is not None:
            try:
                tight = squeeze()
            except Exception as e:  # noqa: BLE001 — a reading that fails is no reason to quit
                self.log.append(f"squeeze: {type(e).__name__}: {e}")
        if tight:
            return f"short of memory: {tight}"
        if now - self.last_work >= IDLE_QUIT:
            return f"nothing to do for {IDLE_QUIT / 60:.0f} minutes"
        return None

    def _quit(self, why: str, quit_chrome) -> None:
        """Quit it now (in a thread: SIGTERM, then up to 30 s for Chrome's own shutdown); no job is handed meanwhile;
        work that came meanwhile asks for it again once it is gone."""
        now = time.monotonic()
        self.quitting, self.quit_at, self.last_work = True, now, now     # a refused quit is tried a whole idle later

        def done(out) -> None:
            self.quitting = False
            if not any(s.ready for s in self.sockets):
                self.last_seen = None            # gone: its last word no longer counts as "connected" (SEEN_FRESH)
            self._note("thrift_chrome_quit", {"why": why, "out": out})
            if self.wake_after_quit or any(not j.done for j in self.queue):
                self.wake_after_quit, self.woke_at = False, None
                self._wake("work came while it quit")
            self._push()
        self._background(quit_chrome, why, done)

    def _background(self, fn, arg, then=None) -> None:
        """`fn(arg)` in a thread — a launchctl call never holds the bridge's loop — and `then(its result)` back in the
        loop. Without a running loop (a bare test): both at once."""
        def safe(a):
            try:
                return fn(a)
            except Exception as e:  # noqa: BLE001 — a start / quit that fails is said in its event
                return f"{type(e).__name__}: {e}"
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            out = safe(arg)
            if then is not None:
                then(out)
            return
        fut = loop.run_in_executor(None, safe, arg)
        if then is not None:
            fut.add_done_callback(lambda f: then(f.result() if not f.cancelled() else "cancelled"))

    # ------------------------------------------------------------ WO56: human steps

    def _broadcast(self, msg: dict) -> bool:
        """`msg` to every ready extension socket. True when one took it."""
        sent = False
        for sock in self.sockets:
            if sock.ready and sock.send(msg):
                sent = True
        return sent

    def sync_steps(self, now: float | None = None) -> bool:
        """The pending human steps to the extension — on a change, and every STEPS_RESEND — and the owner's "show" asks
        delivered. True when the steps went out now."""
        now = time.monotonic() if now is None else now
        steps = self.steps
        if self.steps_source is not None:
            try:
                steps = dict(self.steps_source() or {})
            except Exception as e:  # noqa: BLE001 — a store that can't be read: the steps as they were
                self.log.append(f"steps: {type(e).__name__}: {e}")
        changed = steps != self.steps
        self.steps = steps
        went = False
        if changed or self.steps_sent_at is None or now - self.steps_sent_at >= STEPS_RESEND:
            if self._broadcast({"type": "steps", "steps": steps}):
                self.steps_sent_at, went = now, True
        if self.shows_source is not None:
            try:
                sites = list(self.shows_source() or [])
            except Exception as e:  # noqa: BLE001
                self.log.append(f"shows: {type(e).__name__}: {e}")
                sites = []
            for one in sites:                       # WO69: a site, or (site, its place, how many) side by side
                site, place, of = (one, 0, 1) if isinstance(one, str) else (tuple(one) + (0, 1))[:3]
                self.show(site, place, of)
        return went

    def show(self, site: str, place: int = 0, of: int = 1) -> bool:
        """The owner's "show": that step's window to the front on the Mac for SHOW_FOR (the extension minimizes it after,
        or closes it once the step cleared). With no extension there the Thrift Chrome is asked for and the show waits
        for its hello (SHOW_KEEP). True when it went to the extension now."""
        msg = {"type": "show", "site": site, "ms": int(SHOW_FOR * 1000), **({"place": place, "of": of} if of > 1 else {})}
        if self.steps and self._broadcast({"type": "steps", "steps": self.steps}) and self._broadcast(msg):
            self.pending_shows.pop(site, None)
            return True
        self.pending_shows[site] = time.monotonic()
        self.show_places[site] = (place, of)
        self.want(f"the owner's show ({site})")
        return False

    def _hello_steps(self, sock) -> None:
        """A new extension link: the pending steps at once, then any show that waited for it."""
        if self.steps_source is not None:
            try:
                self.steps = dict(self.steps_source() or {})
            except Exception as e:  # noqa: BLE001 — the steps as they were
                self.log.append(f"steps: {type(e).__name__}: {e}")
        if self.steps or self.steps_source is not None:
            if sock.send({"type": "steps", "steps": self.steps}):
                self.steps_sent_at = time.monotonic()
        now = time.monotonic()
        for site, at in list(self.pending_shows.items()):
            self.pending_shows.pop(site, None)
            place, of = self.show_places.pop(site, (0, 1))
            if now - at < SHOW_KEEP and site in self.steps:
                sock.send({"type": "show", "site": site, "ms": int(SHOW_FOR * 1000),
                           **({"place": place, "of": of} if of > 1 else {})})

    def _note(self, kind: str, detail: dict) -> None:
        if self.on_change is None:
            return
        try:
            self.on_change(kind, detail)
        except Exception as e:  # noqa: BLE001 — the log never breaks the bridge
            self.log.append(f"on_change: {type(e).__name__}: {e}")

    def why_missing(self, chrome_running: bool | None = None) -> str:
        """Why no extension is connected, in the owner's words: its token refused, the Thrift Chrome not running, or
        the extension not knocking at all (off, not loaded, or its token never saved)."""
        if self.refused:
            return ("the extension knocked with a token the bridge refused — open its options in the Thrift Chrome and "
                    "paste the token again (cat ~/thrift/var/ext_token)")
        if chrome_running is False and self.waker is not None:      # WO54 §4: it was asked for and didn't come
            return ("the Thrift Chrome was asked to start but isn't running — see bash ~/thrift-agent/deploy/services.sh "
                    "status and ~/thrift/logs/chrome-cross.err")
        if chrome_running is False:
            return "the Thrift Chrome isn't running — start it: bash ~/thrift-agent/deploy/services.sh start chrome"
        if not self.knocks:
            return ("the Thrift Chrome is open but the extension never knocked — is it on at chrome://extensions, and its "
                    "token saved in its options?")
        return "the extension knocked but isn't connected now — it tries again every 5 s"

    # ------------------------------------------------------------ jobs

    def photo_urls(self, item: str, paths: list[str | Path], site: str = "") -> list[str]:
        """The addresses the extension fetches a job's photos from: under its site too (WO33: Depop's ≤ 8 and Vinted's
        ≤ 20 of one item are different lists, and their jobs run together)."""
        key = f"{site}/{item}" if site else item
        self.photos[key] = [Path(p) for p in paths]
        return [f"{self.base}/photos/{key}/{n}.jpg" for n in range(1, len(paths) + 1)]

    def submit(self, site: str, mode: str, payload: dict, shot: Path | None = None) -> Job:
        now = time.monotonic()
        for jid in [j.id for j in self.jobs.values() if j.done and j.final is not None and now - j.created > 3600]:
            del self.jobs[jid]                    # finished an hour ago: nothing will come for it any more
        learned = {}
        if self.learned_for is not None:          # WO52 §2: the selectors learned for this site, tried first
            try:
                learned = self.learned_for(site) or {}
            except Exception as e:  # noqa: BLE001 — a store that can't be read: the recorded selectors only
                self.log.append(f"learned: {type(e).__name__}: {e}")
        job = Job(id=f"{site}-{uuid.uuid4().hex[:10]}", site=site, mode=mode,
                  payload={"pace": self.pace, "learned": learned, "heal": site in self.askers, **payload}, shot=shot)
        self.jobs[job.id] = job
        self.queue.append(job)
        self._push()
        self.want(f"a {site} {mode} job")         # WO54 §4: no extension → the Thrift Chrome is asked for; the job waits
        return job

    def command(self, job: Job, kind: str) -> None:
        """The go-ahead for a filled form ("submit": the one publish click) or its end ("cancel")."""
        if kind == "submit":
            job.clicked = True
        elif kind == "cancel":
            if job.cancelled:
                return
            job.cancelled = True
        self._send(job, {"type": kind, "job_id": job.id})

    def _send(self, job: Job, msg: dict) -> None:
        """A message for the job's page: over its socket first, else held for the HTTP path's answer."""
        job.commands.append(msg)
        for sock in sorted(self.sockets, key=lambda x: x is not job.sock):      # the job's own socket first
            if sock.ready and sock.send(msg):
                job.commands.remove(msg)
                break

    def drop(self, job: Job) -> None:
        """A job given up on (timed out, or never taken): its later events are ignored. One the extension has in hand
        is called off there (cancel), and the next job waits for its end — at most DRAIN seconds."""
        if job.dropped is not None:
            return
        job.done, job.dropped = True, time.monotonic()
        self.last_work = job.dropped
        try:
            self.queue.remove(job)
        except ValueError:
            pass
        if job.handed is not None and job.final is None:
            self.command(job, "cancel")
        self._push()

    async def settle(self, job: Job, timeout: float = 5.0) -> bool:
        """After a job was called off: wait (at most `timeout`) for the extension's last word on it — its tab closed —
        so a CLI that ends right after doesn't cut the cancel off. True when it came."""
        end = time.monotonic() + timeout
        while job.final is None and time.monotonic() < end and job.handed is not None:
            await asyncio.sleep(0.1)
        return job.final is not None

    def _busy(self, site: str | None = None) -> bool:
        """The extension has a job of this site in hand (any site: `site` None) — one called off counts until it let
        it go (≤ DRAIN)."""
        now = time.monotonic()
        return any(j.handed is not None and j.final is None and (j.dropped is None or now - j.dropped < DRAIN)
                   and (site is None or j.site == site) for j in self.jobs.values())

    def _next(self) -> Job | None:
        """The oldest waiting job whose site has none in hand (the extension runs one job per site, WO33) — none while
        the Thrift Chrome is being quit (WO54 §4: the job would die with it; it waits for the next start)."""
        if self.quitting:
            return None
        # a sale's take-down goes before any other job of its site (Alex, 2026-11-28); otherwise the oldest first
        for job in sorted(list(self.queue), key=lambda j: not j.payload.get("takedown")):
            if job.done:
                self.queue.remove(job)
                continue
            if not self._busy(job.site):
                self.queue.remove(job)
                job.handed = time.monotonic()
                return job
        return None

    def _hold(self, sock: _Socket) -> None:
        """This socket's extension is about to reload (its files changed: a deploy): no job is handed to it for
        RELOAD_HOLD seconds — the reload would lose it; one that stays connected gets the jobs after that."""
        sock.hold_until = time.monotonic() + RELOAD_HOLD
        try:
            asyncio.get_running_loop().call_later(RELOAD_HOLD + 0.05, self._push)
        except RuntimeError:
            pass                                    # no loop (a test calling it bare): the next event pushes

    def _push(self) -> None:
        """Every job that can start now (one per site) to a ready socket."""
        now = time.monotonic()
        for sock in self.sockets:
            if not sock.ready or sock.hold_until > now:
                continue
            while (job := self._next()) is not None:
                if sock.send({"type": "job", "job": job.message()}):
                    job.sock = sock
                else:
                    job.handed = None
                    self.queue.appendleft(job)
                    break

    def _event(self, ev: dict) -> list[dict]:
        """One event from the extension: recorded on its job and queued for the driver. Returns the job's commands
        not yet delivered (the HTTP path's answer). An event for a job given up on, or a second last word, is ignored."""
        job = self.jobs.get(str(ev.get("job_id") or ""))
        if job is None:
            if not ev.get("job_id") and ev.get("event") in EXT_EVENTS:
                self._ext_event(ev)
            return []
        kind = ev.get("event")
        self.last_work = job.heard = time.monotonic()    # WO54 §4: the idle clock; WO56b: the job is known over there
        if kind == "error" and ev.get("stage") == "busy" and job.final is None:
            held = self._held_in(str(ev.get("message") or ""))
            if self._ghost(held):                        # it refuses for a job that ended, or one it never spoke of
                self._strike(job.site, f"the extension refused a {job.site} job for {held}, a job it took and never "
                                       "spoke of")
        elif job.final is None:
            self.strikes[job.site] = 0                   # a real word about a job of that site: it works there
        if kind in FINAL and job.final is None:  # WO54 §4: a page left there for the owner keeps the Thrift Chrome open
            if kind == "error" and ev.get("page") in OWNER_PAGES:
                self.left_for_owner[job.site] = (str(ev.get("page")), self.last_work)
            elif kind == "result":
                self.left_for_owner.pop(job.site, None)
        if job.dropped is not None:              # given up on: only its end matters (the extension is free again)
            if kind in FINAL and job.final is None:
                job.final = ev
                self._push()
            out, job.commands = job.commands, []
            return out
        if kind == "screenshot":
            self._keep_shot(job, ev)
        elif kind == "step":
            job.steps.append({k: ev.get(k) for k in ("name", "ok", "detail", "clicked", "ms")})
        elif kind == "progress" and ev.get("challenge") == "waiting":
            job.extra = max(job.extra, CHALLENGE_EXTRA)  # WO56: the page waits out a "Just a moment" (2 min at most)
        if kind == "ask":                        # WO52 §2: a field the page couldn't find — the driver answers
            self._ask(job, ev)
        elif kind == "learned" and self.on_learned is not None:
            try:
                self.on_learned(job.site, ev)
            except Exception as e:  # noqa: BLE001 — never breaks the job
                self.log.append(f"learned: {type(e).__name__}: {e}")
        if kind in ("step", "progress", "note") and job.listener is not None:   # note: a line for the row's notes
            try:
                job.listener(ev)
            except Exception as e:  # noqa: BLE001 — a listener never breaks the job
                self.log.append(f"listener: {type(e).__name__}: {e}")
        if kind in FINAL:
            if job.final is not None:
                return []
            job.final, job.done = ev, True
        if kind != "waiting":
            job._events.put_nowait(ev)
        out, job.commands = job.commands, []
        if kind in FINAL:
            self._push()
        return out

    def _rehand(self, holding: set[str]) -> int:
        """WO56b (live 2026-11-09 10:32 PM: the Thrift Chrome, started for two form checks, reloaded itself for the
        deploy's files right after both jobs were handed; the reloaded copy knew nothing of them and each waited out its
        3 minutes): a copy of the extension names in its hello the jobs it holds. A job handed earlier that it doesn't
        hold, that no copy ever said a word about, neither clicked nor given up on, was lost with the copy that took it
        and is handed again (the event `ext_job_rehanded`). Nothing of it can be live — a publish needs its `ready` and
        then our go-ahead. A copy too old to name them changes nothing. Returns how many."""
        n = 0
        for job in list(self.jobs.values()):
            if (job.handed is None or job.done or job.final is not None or job.clicked or job.dropped is not None
                    or job.heard is not None or job.id in holding):
                continue
            job.handed, job.sock = None, None
            self.queue.appendleft(job)
            n += 1
            self._ext_event({"event": "rehanded", "site": job.site, "mode": job.mode, "job": job.id})
        return n

    @staticmethod
    def _held_in(message: str) -> str | None:
        """The job a "busy" refusal names: "another vinted job is running (vinted-02c637bf73)"."""
        import re
        m = re.search(r"\(([a-z]+-[0-9a-f]{6,})\)", message)
        return m[1] if m else None

    def _ghost(self, held: str | None) -> bool:
        """A job the extension says it holds that is no longer one in hand here: unknown, ended (as not taken too), or
        given up on without the extension ever speaking of it."""
        if not held:
            return False
        job = self.jobs.get(held)
        return job is None or job.final is not None or job.silent or (job.dropped is not None and job.heard is None)

    def _strike(self, site: str, why: str) -> None:
        self.strikes[site] = self.strikes.get(site, 0) + 1
        if self.strikes[site] >= FROZEN_STRIKES and self.frozen_why is None:
            self.frozen_why = why

    def expire_silent(self, now: float | None = None) -> list[Job]:
        """Alex, 2026-11-28: a job taken (or taken again) that has said nothing for NO_WORD is ended as "not taken": its
        driver hears an error (stage "not_taken": nothing was opened — the work waits and is tried again, never a
        failure of the listing), its site is free, the extension is told to let it go, and it is a strike (`_strike`;
        the second in a row restarts the Thrift Chrome — `watch_tick`). Returns the jobs ended now."""
        now = time.monotonic() if now is None else now
        out = []
        for job in list(self.jobs.values()):
            if job.handed is None or job.heard is not None or job.final is not None or job.silent:
                continue
            if now - job.handed < NO_WORD + job.extra:
                continue
            job.silent = True
            job.final = {"event": "error", "job_id": job.id, "stage": "not_taken", "page": "unknown",
                         "message": NOT_TAKEN}
            job.done = True
            job._events.put_nowait(job.final)       # a driver still waiting hears it at once
            if not job.cancelled:
                self.command(job, "cancel")           # the extension, if it works at all, lets it go
            self._ext_event({"event": "not_taken", "site": job.site, "mode": job.mode, "job": job.id})
            self._strike(job.site, f"a {job.site} {job.mode} job taken and never spoken of in {NO_WORD / 60:.0f} min")
            out.append(job)
        if out:
            self._push()
        return out

    def _ext_event(self, ev: dict) -> None:
        """One of the extension's own events (no job): kept, and handed to `on_ext_event` — never breaking the link."""
        record = {k: v for k, v in ev.items() if k != "type"}
        self.ext_events.append({k: v for k, v in record.items() if k != "image_b64"})   # WO69: no picture kept
        if self.on_ext_event is not None:
            try:
                self.on_ext_event(record)
            except Exception as e:  # noqa: BLE001 — a record; the socket goes on
                self.log.append(f"ext event: {type(e).__name__}: {e}")

    def _ask(self, job: Job, ev: dict) -> None:
        """WO52 §2: the page asks which control is a field (or which option means our value). The site's asker (the
        driver: heal.pick — forbidden controls never offered, never accepted) runs in a thread; its answer goes to the
        page as {"type": "answer", "job_id", "ask_id", "pick"} — "none" when there is no asker or no answer."""
        asker = self.askers.get(job.site)

        def say(chosen) -> None:
            if not job.done:
                self._send(job, {"type": "answer", "job_id": job.id, "ask_id": ev.get("ask_id"),
                                 "pick": chosen or "none"})

        async def answer() -> None:
            chosen = None
            if asker is not None:
                try:
                    chosen = await asyncio.to_thread(asker, job, ev)
                except Exception as e:  # noqa: BLE001 — a failed question is "none": the step fails as before
                    self.log.append(f"ask: {type(e).__name__}: {e}")
            say(chosen)
        try:
            asyncio.get_running_loop().create_task(answer())
        except RuntimeError:                      # no loop (a bare test): answered "none" at once
            say(None)

    def _keep_shot(self, job: Job, ev: dict) -> None:
        label = "".join(c for c in str(ev.get("label") or "page") if c.isalnum() or c in "-_")[:40] or "page"
        record = {"label": label, "url": ev.get("url"), "error": ev.get("error"), "png": None, "html": None}
        base = None
        if job.shot is not None:      # the filled form is the job's own evidence path; the others are named after it
            base = job.shot if label == "form" else job.shot.with_name(f"{job.shot.stem}-{label}")
        elif self.shots_dir is not None and label in STOP_LABELS:
            # WO56: a stop page met by a job with no evidence path of its own (a check, a take-down, an order sweep): its
            # picture kept all the same — a human step's one message carries it
            base = Path(self.shots_dir) / f"{job.site}-{job.mode}-{time.strftime('%Y%m%d-%H%M%S')}-{label}"
        if base is not None:
            try:
                base.parent.mkdir(parents=True, exist_ok=True)
                if ev.get("png_b64"):
                    path = base.with_suffix(".png")
                    path.write_bytes(base64.b64decode(ev["png_b64"]))
                    record["png"] = str(path)
                if ev.get("html"):
                    path = base.with_suffix(".html")
                    path.write_text(str(ev["html"]), encoding="utf-8")
                    record["html"] = str(path)
            except (OSError, ValueError) as e:
                record["error"] = f"{record['error'] or ''} keep: {type(e).__name__}: {e}".strip()
        job.shots.append(record)

    # ------------------------------------------------------------ the watch

    def watch_tick(self, now: float, in_window: bool, start_chrome, say, restart_chrome=None, quit_chrome=None,
                   squeeze=None) -> str | None:
        """WO54 §4: connected with nothing to do (`quit_reason`) → the Thrift Chrome quit (`quit_chrome`, in a
        thread). Work waiting and no extension: WAKE_AGAIN (2 min) after it was asked for → asked again
        (`start_chrome`); after 5 (WO49): restarted — it can run with its extension asleep; after 10: one ops line
        (`say`; the caller keeps it to once a window). No work waiting → nothing: a Chrome quit on purpose, or not
        started yet, is no missing extension. WO49 (live 2026-10-24: the night's maintenance wakes added up to
        "5 minutes" and the line came the moment the lid opened): only lid-open time counts — the clock starts again
        when the window opens. WO56: first the pending human steps and the owner's "show" asks (`sync_steps`). Returns
        what it did."""
        self.sync_steps(now)
        self.expire_silent(now)
        if (self.frozen_why and restart_chrome is not None and in_window
                and (self.frozen_restart_at is None or now - self.frozen_restart_at >= FROZEN_AGAIN)):
            why, self.frozen_why, self.strikes = self.frozen_why, None, {}
            self.frozen_restart_at, self.restart_why = now, f"frozen: {why}"
            self._ext_event({"event": "frozen", "why": why})
            try:
                restart_chrome()
            finally:
                self.restart_why = None
            return "chrome restarted (frozen)"
        if self.connected():
            self.wanted_at = self.woke_at = None
            self.chrome_started, self.chrome_restarted, self.said_missing = None, None, False
            if quit_chrome is not None and not self.quitting and (why := self.quit_reason(now, squeeze)):
                self._quit(why, quit_chrome)
                return "chrome quit"
            return None
        if not in_window:
            self.window_back = None
            return None
        if self.window_back is None:
            self.window_back = now
        if self.wanted_at is None and any(not j.done for j in self.queue):
            self.wanted_at = now                   # a job waits (one submitted before the bridge had a waker)
        if self.wanted_at is None or self.quitting:
            return None                            # nothing waits for it: asleep on purpose, or never needed yet
        missing = now - max(self.wanted_at, self.window_back)
        if missing >= WAKE_AGAIN and self.chrome_started is None:
            self.chrome_started = now
            start_chrome()
            return "chrome started"
        if restart_chrome is not None and missing >= RESTART_CHROME_AFTER and self.chrome_restarted is None:
            self.chrome_restarted = now
            restart_chrome()
            return "chrome restarted"
        if missing >= SAY_AFTER and not self.said_missing:
            self.said_missing = True
            say(MISSING_LINE)
            return "said"
        return None

    def announce_files(self) -> bool:
        """ext/ changed on disk (a deploy pulled new extension code): the connected extension is told the new hash, and
        reloads itself between jobs (background.js maybeReload) — no poster restart needed. True when it was told."""
        h = files_hash(self.ext_dir)
        if h == self.ext_hash:
            return False
        self.ext_hash = h
        for sock in self.sockets:
            if sock.ready:
                sock.send({"type": "welcome", "ext_hash": h})
                self._hold(sock)
        return True

    async def watch(self, in_window, start_chrome, say, state=None, every: float | None = None,
                    restart_chrome=None, quit_chrome=None, squeeze=None) -> None:
        """Every WATCH_EVERY seconds: watch_tick(), the extension's files (announce_files), and `state(available)` for
        thrift status and the daily window (WO54 §4: a Thrift Chrome asleep counts — it opens for the next job)."""
        while True:
            await asyncio.sleep(WATCH_EVERY if every is None else every)
            try:
                if state is not None:
                    state(self.available())
                self.announce_files()
                self.watch_tick(time.monotonic(), bool(in_window()), start_chrome, say, restart_chrome, quit_chrome,
                                squeeze)
            except Exception as e:  # noqa: BLE001 — the watch never stops the poster
                self.log.append(f"watch: {type(e).__name__}: {e}")

    # ------------------------------------------------------------ the server

    def _authorized(self, headers: dict) -> bool:
        given = headers.get("x-thrift-token", "")
        return bool(given) and secrets.compare_digest(given, self.token)

    def _host_ok(self, headers: dict) -> bool:
        host = headers.get("host", "").split(":")[0].lower()
        return host in ("127.0.0.1", "localhost")

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await asyncio.wait_for(_read_request(reader), 20)
        except (TimeoutError, asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError):
            writer.close()
            return
        if request is None:
            writer.close()
            return
        method, path, headers, body = request
        try:
            if path == "/ext" and headers.get("upgrade", "").lower() == "websocket":
                await self._websocket(reader, writer, headers)
                return
            status, out_headers, payload = self._http(method, path, headers, body)
        except Exception as e:  # noqa: BLE001 — a bad request never takes the poster down
            status, out_headers, payload = 500, {}, json.dumps({"error": type(e).__name__}).encode()
        try:
            writer.write(_response(status, out_headers, payload))
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    def _cors(self, headers: dict) -> dict:
        origin = headers.get("origin", "")
        if origin in SITE_ORIGINS:
            return {"Access-Control-Allow-Origin": origin, "Vary": "Origin",
                    "Access-Control-Allow-Headers": "X-Thrift-Token, Content-Type",
                    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
                    "Access-Control-Allow-Private-Network": "true"}
        return {"Vary": "Origin"}

    def _http(self, method: str, raw_path: str, headers: dict, body: bytes) -> tuple[int, dict, bytes]:
        cors = self._cors(headers)
        path = urlparse(raw_path).path
        if not self._host_ok(headers):
            return 403, {}, b'{"error": "host"}'
        if method == "OPTIONS":
            return 204, cors, b""
        if path == "/health":
            return 200, cors, b'{"ok": true}'
        if headers.get("x-thrift-token"):
            self.knocks += 1
        if not self._authorized(headers):
            if headers.get("x-thrift-token"):
                self.refused += 1
            return 401, cors, b'{"error": "token"}'
        self.last_seen = self.last_polled = time.monotonic()
        self.refused = 0
        if method == "GET" and path == "/jobs/next":
            # WO56b: the way in while its socket is down hands a job only to a copy that says it loaded OUR files — one
            # about to reload (a deploy's new files) or too old to say would lose it; told our hash, it reloads instead
            told = {**cors, "X-Thrift-Hash": self.ext_hash}
            if headers.get("x-thrift-loaded") != self.ext_hash:
                return 204, told, b""
            job = self._next()
            return (204, told, b"") if job is None else (200, told, json.dumps(job.message()).encode())
        if method == "POST" and path == "/events":
            try:
                ev = json.loads(body or b"{}")
            except ValueError:
                return 400, cors, b'{"error": "json"}'
            return 200, cors, json.dumps({"commands": self._event(ev if isinstance(ev, dict) else {})}).encode()
        if method == "GET" and path.startswith("/photos/"):
            parts = [unquote(p) for p in path.split("/")[2:]]          # <item>/<n>.jpg or <site>/<item>/<n>.jpg
            if len(parts) in (2, 3) and parts[-1].endswith(".jpg") and parts[-1][:-4].isdigit():
                files = self.photos.get("/".join(parts[:-1])) or []
                n = int(parts[-1][:-4])
                if 1 <= n <= len(files) and files[n - 1].is_file():
                    photo = files[n - 1]
                    kind = "image/png" if photo.suffix.lower() == ".png" else "image/jpeg"
                    return 200, {**cors, "Content-Type": kind, "Cache-Control": "no-store"}, photo.read_bytes()
            return 404, cors, b'{"error": "photo"}'
        return 404, cors, b'{"error": "path"}'

    async def _websocket(self, reader, writer, headers: dict) -> None:
        origin = headers.get("origin", "")
        key = headers.get("sec-websocket-key", "")
        if not self.ws_enabled or not self._host_ok(headers) or not origin.startswith("chrome-extension://") or not key:
            writer.write(_response(403, {}, b""))
            await writer.drain()
            writer.close()
            return
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                      f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode())
        await writer.drain()
        sock = _Socket(reader, writer)
        try:
            hello = await asyncio.wait_for(sock.receive(), 10)
            self.knocks += 1
            if not isinstance(hello, dict) or hello.get("type") != "hello" or \
                    not secrets.compare_digest(str(hello.get("token") or ""), self.token):
                self.refused += 1
                sock.send({"type": "refused"})
                await sock.flush()
                return
            sock.ready = True
            self.refused = 0                        # the right token now
            self.sockets.add(sock)
            self.last_seen = self.connected_at = time.monotonic()
            self.wanted_at = self.woke_at = None    # WO54 §4: whatever was asked for has come
            sock.send({"type": "welcome", "ext_hash": self.ext_hash})
            self._hello_steps(sock)                 # WO56: the human steps it holds, and a show that waited for it
            if hello.get("loaded") != self.ext_hash:    # it loaded other files than ours: it reloads now (a deploy)
                self._hold(sock)
            if isinstance(hello.get("holding"), list):  # WO56b: the jobs this copy holds — one an earlier copy took
                self._rehand({str(x) for x in hello["holding"]})      # and never spoke of is handed again
            for job in self.jobs.values():          # a go-ahead its old socket never delivered (it reconnected)
                if job.handed is not None and not job.done and job.commands:
                    for cmd in job.commands:
                        sock.send(cmd)
                    job.commands, job.sock = [], sock
            self._push()
            while True:
                msg = await sock.receive()
                if msg is None:
                    return
                self.last_seen = time.monotonic()
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "ping":
                    sock.send({"type": "pong"})
                    self._pinged(msg)
                elif msg.get("type") == "event":
                    for cmd in self._event({k: v for k, v in msg.items() if k != "type"}):
                        sock.send(cmd)
        except (TimeoutError, asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError):
            return
        finally:
            if sock.ready and not self.quitting and self._busy():
                self.lost_mid_job = time.monotonic()     # WO54 §4: gone with a job in hand, not by our quit
            sock.ready = False
            self.sockets.discard(sock)
            sock.close()

    def _pinged(self, msg: dict) -> None:
        """WO54 §4: what the extension's ping says — a Thrift Chrome window has the owner's focus (`using`: it isn't
        quit under her hands), and how many tabs and windows it holds."""
        if msg.get("using"):
            self.owner_at = time.monotonic()
        for key, attr in (("tabs", "ext_tabs"), ("windows", "ext_windows")):
            if isinstance(msg.get(key), int) and not isinstance(msg.get(key), bool):
                setattr(self, attr, msg[key])


# ---------------------------------------------------------------- HTTP and WebSocket plumbing

async def _read_request(reader: asyncio.StreamReader):
    head = await reader.readuntil(b"\r\n\r\n")
    if len(head) > 16384:
        raise ValueError("headers too long")
    lines = head.decode("latin-1").split("\r\n")
    parts = lines[0].split(" ")
    if len(parts) < 3:
        raise ValueError("request line")
    method, path = parts[0].upper(), parts[1]
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    length = int(headers.get("content-length") or 0)
    if length > MAX_BODY:
        raise ValueError("body too large")
    body = await reader.readexactly(length) if length else b""
    return method, path, headers, body


_REASONS = {101: "Switching Protocols", 200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized",
            403: "Forbidden", 404: "Not Found", 500: "Internal Server Error"}


def _response(status: int, headers: dict, body: bytes) -> bytes:
    head = [f"HTTP/1.1 {status} {_REASONS.get(status, 'OK')}", "Connection: close", f"Content-Length: {len(body)}"]
    if body and "Content-Type" not in headers:
        headers = {**headers, "Content-Type": "application/json"}
    head += [f"{k}: {v}" for k, v in headers.items()]
    return ("\r\n".join(head) + "\r\n\r\n").encode("latin-1") + body


class _Socket:
    """One WebSocket (RFC 6455): text frames of JSON, the client's frames masked, fragments joined, ping answered."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        self.reader, self.writer = reader, writer
        self.ready = False
        self.closed = False
        self.hold_until = 0.0                       # no job before this (its extension is reloading)

    def send(self, obj) -> bool:
        if self.closed:
            return False
        try:
            self.writer.write(_frame(json.dumps(obj).encode(), 0x1))
            return True
        except (ConnectionError, RuntimeError):
            self.closed = True
            return False

    async def flush(self) -> None:
        try:
            await self.writer.drain()
        except ConnectionError:
            self.closed = True

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            try:
                self.writer.write(_frame(b"", 0x8))
            except (ConnectionError, RuntimeError):
                pass
        try:
            self.writer.close()
        except RuntimeError:
            pass

    async def receive(self):
        """The next message as JSON (None when the socket closes)."""
        data, kind = b"", None
        while True:
            b1, b2 = await self.reader.readexactly(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            masked, n = b2 & 0x80, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", await self.reader.readexactly(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", await self.reader.readexactly(8))[0]
            if n > MAX_BODY:
                raise ValueError("frame too large")
            mask = await self.reader.readexactly(4) if masked else b""
            payload = await self.reader.readexactly(n)
            if masked:
                payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload)) if n < 4096 else _unmask(payload, mask)
            if opcode == 0x8:
                return None
            if opcode == 0x9:
                self.writer.write(_frame(payload, 0xA))
                continue
            if opcode == 0xA:
                continue
            if opcode in (0x1, 0x2):
                kind, data = opcode, payload
            elif opcode == 0x0:
                data += payload
            if fin and kind is not None:
                await self.flush()
                try:
                    return json.loads(data.decode("utf-8"))
                except ValueError:
                    return {}


def _unmask(payload: bytes, mask: bytes) -> bytes:
    n = len(payload)
    key = int.from_bytes((mask * (n // 4 + 1))[:n], "big")
    return (int.from_bytes(payload, "big") ^ key).to_bytes(n, "big")


def _frame(payload: bytes, opcode: int) -> bytes:
    n = len(payload)
    if n < 126:
        head = struct.pack(">BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack(">BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack(">BBQ", 0x80 | opcode, 127, n)
    return head + payload
