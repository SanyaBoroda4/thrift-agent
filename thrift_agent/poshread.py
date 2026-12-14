"""WO74 §8 4 (the owner, 2026-12-11: "stop the plain reads that needed the TLS change, and never work around a site's
block again"): Poshmark is read only through the poster's own Chrome — a page loaded in a tab of its Playwright
profile, with the browser's own defaults — never by plain HTTP.

Before: every public Poshmark page (the check after List, the closet every 30 minutes, the photo check, the edits'
read-backs, the imports, the relist looks) was a plain HTTP GET from the Mac with a TLS setting changed on purpose
(`crosslist._tls`, P-256): Poshmark's CloudFront had answered Python 3.14's own handshake "403 Request blocked"
(WO33, Oct 9) — a block worked around. That setting is gone with them.

Now `get(url, purpose)` → (status, page text, final url), the same shape postcheck and crosslist parse:
- called from a worker thread (`asyncio.to_thread`, as every caller already does), it hands the read to the Poshmark
  worker's own loop — where the browser lives — and waits for it (`install` names that loop and its browser);
- one page at a time, a random 10–40 s after the last one (poshpace.page_gap), in a tab of its own, closed after;
- nothing while Poshmark restricts the account (poshpace §8 6), except the daily look and posh-restore's (`purpose`
  "look" / "restore"); nothing outside poshmark.com; nothing without the browser (a CLI process, the quiet hours) and
  nothing from the loop's own thread (it would wait on itself): (None, "", url) — "unread", never "absent".
Each page read is counted for the day (kv `posh_reads`)."""
from __future__ import annotations

import asyncio
import threading
import time
from urllib.parse import urlparse

HOSTS = ("poshmark.com", "www.poshmark.com")
TIMEOUT = 240.0                     # a caller waits at most this long (the pace and a slow page included)
GOTO_MS = 30_000
OPEN = ("look", "restore")          # the reads still made while the account is restricted

_LOOP: asyncio.AbstractEventLoop | None = None
_THREAD: int | None = None
_BROWSER = None                     # the worker's Browser (parallel.Browser: .ctx, .alive) or a context holder
_DB = None                          # the Poshmark worker's own DB connection (its thread)
_LOCK: asyncio.Lock | None = None
_LAST = 0.0


class _Holder:
    """A plain context as a Browser: a CLI session's (`session`)."""

    def __init__(self, ctx):
        self.ctx, self.alive = ctx, True


def install(loop: asyncio.AbstractEventLoop, browser, db) -> None:
    """From the Poshmark worker's own thread, its loop running: reads go to this loop, this browser, this DB."""
    global _LOOP, _THREAD, _BROWSER, _DB, _LOCK
    _LOOP, _THREAD, _BROWSER, _DB = loop, threading.get_ident(), browser, db
    _LOCK = asyncio.Lock()


def uninstall() -> None:
    global _LOOP, _THREAD, _BROWSER, _DB, _LOCK
    _LOOP = _THREAD = _BROWSER = _DB = _LOCK = None


def installed() -> bool:
    return _LOOP is not None


def _ours(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return False
    return host in HOSTS


def get(url: str, purpose: str = "read") -> tuple:
    """A Poshmark page through the poster's Chrome: (status, text, final url); (None, "", url) when it can't be read
    here and now (see the module) — the callers take that as "unread", never as "gone"."""
    loop = _LOOP
    if loop is None or not _ours(url) or threading.get_ident() == _THREAD:
        return None, "", url
    try:
        asyncio.get_running_loop()
        return None, "", url        # never block a running loop (the poster's main one too): read via asyncio.to_thread
    except RuntimeError:
        pass
    try:
        fut = asyncio.run_coroutine_threadsafe(_fetch(url, purpose), loop)
        return fut.result(timeout=TIMEOUT)
    except Exception:  # noqa: BLE001 — a read that didn't happen is "unread"
        return None, "", url


def getter(purpose: str):
    """`get` with its purpose bound: a `get=` for postcheck / poshrestore."""
    return lambda url: get(url, purpose)


async def served(resp, page) -> str:
    """A Poshmark page's HTML as Poshmark SENT it — the navigation's own answer, read by the browser itself — which
    carries the page state (`__INITIAL_STATE__`) every reader parses. The page as drawn (`page.content()`) no longer
    holds that script once the page has run (live 2026-12-13: her closet showed 48 listings while every in-browser read
    found no state — the restriction's daily look said "unread" three days running, `posh-restore` "her closet lists no
    listing"). The drawn page only when the answer's body can't be read."""
    if resp is not None:
        try:
            text = await resp.text()
            if text:
                return text
        except Exception:  # noqa: BLE001 — a body the browser no longer holds: the drawn page
            pass
    return await page.content()


async def _fetch(url: str, purpose: str) -> tuple:
    global _LAST
    from thrift_agent import poshpace
    db = _DB
    if db is not None and poshpace.restricted(db) and purpose not in OPEN:
        return None, "", url
    lock = _LOCK or asyncio.Lock()
    async with lock:
        wait = _LAST + poshpace.page_gap() - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        browser = _BROWSER
        if browser is None or not getattr(browser, "alive", False):
            return None, "", url
        page = None
        try:
            page = await browser.ctx.new_page()
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=GOTO_MS)
            status = resp.status if resp is not None else None
            text = await served(resp, page) if status is not None else ""
            final = page.url
        except Exception:  # noqa: BLE001 — the page didn't come: unread
            status, text, final = None, "", url
        finally:
            _LAST = time.monotonic()
            if page is not None:
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass
            if db is not None:
                try:
                    poshpace.note_read(db, purpose)
                except Exception:  # noqa: BLE001 — a count never stops a read
                    pass
    return status, text, final


class session:
    """`async with poshread.session(ctx, db):` — a CLI process's own browser context (gui_once.sh: the poster
    stopped) serving `get` for what runs in its worker threads (`asyncio.to_thread`): posh-restore."""

    def __init__(self, ctx, db):
        self.ctx, self.db = ctx, db

    async def __aenter__(self):
        install(asyncio.get_running_loop(), _Holder(self.ctx), self.db)
        return self

    async def __aexit__(self, *exc):
        uninstall()
        return False
