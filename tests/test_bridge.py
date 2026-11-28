"""WO32: the extension bridge (thrift_agent/bridge.py) and the extension driver (post/ext_driver.py), without a browser:
the token, the host and origin checks, CORS for the two sites only, the photos, one job at a time, the socket and the
alarm's HTTP path, the watch (2 minutes → the Thrift Chrome started, 5 → one ops line a window), a result recorded in
`listings`, the publish gate, the one go-ahead, the shop check after an interrupted publish, the stop pages — and the
files around it: the manifest's permissions, the LaunchAgent's switches, the reload hash."""
import asyncio
import base64
import json
import plistlib
import re
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from ext_fake import PNG, FakeExtension, ws_open, ws_recv, ws_send

from thrift_agent import bridge as bm
from thrift_agent import crosslist, notify
from thrift_agent.config import ROOT, Settings
from thrift_agent.db import DB
from thrift_agent.post import ext_driver, runner
from thrift_agent.post.base import AccountBlocked, Outcome, PosterError
from thrift_agent.post.depop_api import DepopApiPoster, product_request
from thrift_agent.post.ext_driver import ExtensionPoster
from thrift_agent.schema import Render

TOKEN = "bridge-test-token-" + "z" * 30
TITLE = "Tory Burch Red Ballet Flats size 7.5"
RENDER = Render(marketplace="vinted", title=TITLE, description="Red flats.", tags=[], brand="Tory Burch",
                department="Women", category="Shoes", subcategory=None, size="7.5", colors=["Red"],
                condition="good", price=85, photos=[], sku="i_1")


def run(coro):
    return asyncio.run(coro)


class Fields(SimpleNamespace):
    def model_dump(self):
        return dict(self.__dict__)


def vinted_fields(photos=("/w/cover.jpg",)):
    return Fields(category_id=2955, category_path="Women > Shoes > Ballerinas", title=TITLE,
                  description=f"{TITLE}\n\nRed flats.", brand="Tory Burch", size="7.5", condition="Good",
                  colors=["Red"], materials=[], skirt_length=None, package_sizes=["SMALL", "MEDIUM"], price=85,
                  photos=list(photos), guesses=[])


def depop_fields():
    return Fields(category="Women > Footwear > Ballet shoes", description=f"{TITLE}\n\nRed flats.\n\n#toryburch",
                  brand="Tory Burch", size="US 7.5", condition="Used - Good", colors=["Red"], source=[], age=None,
                  style=[], attributes={}, shipping="Depop Shipping", package_size="Small", price=85,
                  photos=["/w/cover.jpg"], guesses=[])


@pytest.fixture
def selectors(tmp_path):
    """A copy of ext/selectors.json with nothing recorded yet; `verify(*steps)` marks steps recorded for both sites."""
    data = json.loads((bm.EXT_DIR / "selectors.json").read_text(encoding="utf-8"))
    for site in ("vinted", "depop"):
        for step in data[site]["steps"].values():
            step["verified"] = False
    path = tmp_path / "selectors.json"

    def verify(*steps):
        for site in ("vinted", "depop"):
            for name in steps or data[site]["steps"]:
                if name in data[site]["steps"]:              # hide is Vinted's, mark_sold Depop's
                    data[site]["steps"][name]["verified"] = True
        path.write_text(json.dumps(data), encoding="utf-8")
        return path
    path.write_text(json.dumps(data), encoding="utf-8")
    verify.path = path
    return verify


async def _bridge(**kw) -> bm.Bridge:
    return await bm.Bridge(TOKEN, port=0, pace=0.01, **kw).start()


def _client(b: bm.Bridge) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=b.base, timeout=5)


# ---------------------------------------------------------------- HTTP: token, host, CORS, photos

def test_the_token_and_the_host_are_checked():
    async def go():
        b = await _bridge()
        async with _client(b) as c:
            assert (await c.get("/health")).status_code == 200                       # nothing in it: no token
            assert (await c.get("/jobs/next")).status_code == 401
            assert (await c.get("/jobs/next", headers={"X-Thrift-Token": "wrong"})).status_code == 401
            assert (await c.get("/jobs/next", headers={"X-Thrift-Token": TOKEN})).status_code == 204
            r = await c.get("/jobs/next", headers={"X-Thrift-Token": TOKEN, "Host": "evil.example"})
            assert r.status_code == 403                                               # DNS rebinding: refused
            assert (await c.post("/events", headers={"X-Thrift-Token": "wrong"}, json={})).status_code == 401
        await b.close()
    run(go())


def test_cors_answers_only_the_two_sites():
    async def go():
        b = await _bridge()
        async with _client(b) as c:
            for origin in bm.SITE_ORIGINS:
                r = await c.get("/health", headers={"Origin": origin})
                assert r.headers["access-control-allow-origin"] == origin
                pre = await c.options("/photos/i_1/1.jpg", headers={"Origin": origin})
                assert pre.status_code == 204 and "X-Thrift-Token" in pre.headers["access-control-allow-headers"]
            for origin in ("https://evil.example", "https://www.vinted.com.evil.example", "null"):
                r = await c.get("/health", headers={"Origin": origin})
                assert "access-control-allow-origin" not in r.headers
        await b.close()
    run(go())


def test_photos_are_served_with_the_token_cover_first(tmp_path):
    cover, back = tmp_path / "cover.jpg", tmp_path / "back.jpg"
    cover.write_bytes(b"\xff\xd8cover")
    back.write_bytes(b"\xff\xd8back")

    async def go():
        b = await _bridge()
        urls = b.photo_urls("i_1", [cover, back])
        assert urls == [f"{b.base}/photos/i_1/1.jpg", f"{b.base}/photos/i_1/2.jpg"]
        h = {"X-Thrift-Token": TOKEN}
        async with _client(b) as c:
            r = await c.get("/photos/i_1/1.jpg", headers=h)
            assert r.status_code == 200 and r.content == b"\xff\xd8cover" and r.headers["content-type"] == "image/jpeg"
            assert (await c.get("/photos/i_1/2.jpg", headers=h)).content == b"\xff\xd8back"
            assert (await c.get("/photos/i_1/3.jpg", headers=h)).status_code == 404
            assert (await c.get("/photos/i_9/1.jpg", headers=h)).status_code == 404
            assert (await c.get("/photos/i_1/1.jpg")).status_code == 401
            assert (await c.get("/photos/i_1/..%2F..%2Fstate.db", headers=h)).status_code == 404
        await b.close()
    run(go())


# ---------------------------------------------------------------- jobs

def test_one_job_at_a_time_per_site_through_the_alarms_poll():
    """The extension's HTTP path (its socket down): GET /jobs/next hands out one job PER SITE (WO33: Depop and Vinted run
    together); a site's next job only once its first has its last word; an event's answer carries the job's go-ahead."""
    async def go():
        b = await _bridge()
        first = b.submit("vinted", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
        again = b.submit("vinted", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
        other = b.submit("depop", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
        h = {"X-Thrift-Token": TOKEN, "X-Thrift-Loaded": bm.files_hash()}     # WO56b: the files it loaded are ours
        async with _client(b) as c:
            got = (await c.get("/jobs/next", headers=h)).json()
            assert got["job_id"] == first.id and got["site"] == "vinted" and got["mode"] == "dry_run"
            assert got["pace"] == 0.01 and b.connected()
            assert (await c.get("/jobs/next", headers=h)).json()["job_id"] == other.id     # Depop's, beside it
            assert (await c.get("/jobs/next", headers=h)).status_code == 204               # Vinted's second waits
            b.command(first, "submit")
            r = await c.post("/events", headers=h, json={"event": "waiting", "job_id": first.id})
            assert r.json() == {"commands": [{"type": "submit", "job_id": first.id}]} and first.clicked
            await c.post("/events", headers=h, json={"event": "step", "job_id": first.id, "name": "title", "ok": True})
            await c.post("/events", headers=h, json={"event": "result", "job_id": first.id, "url": "u"})
            assert (await c.get("/jobs/next", headers=h)).json()["job_id"] == again.id
        assert (await first.wait(("result",), 1))["url"] == "u" and first.steps[0]["name"] == "title"
        await b.close()
    run(go())


def test_a_job_s_photos_are_served_under_its_site():
    """Depop's ≤ 8 and Vinted's ≤ 20 photos of one item are different lists, and their jobs run together (WO33)."""
    async def go(tmp):
        from PIL import Image
        a, z = tmp / "a.jpg", tmp / "z.jpg"
        Image.new("RGB", (4, 4), (255, 0, 0)).save(a)
        Image.new("RGB", (4, 4), (0, 0, 255)).save(z)
        b = await _bridge()
        try:
            dep = b.photo_urls("i_1", [a], "depop")
            vin = b.photo_urls("i_1", [z, a], "vinted")
            async with _client(b) as c:
                h = {"X-Thrift-Token": TOKEN}
                d1 = (await c.get(dep[0].replace(b.base, ""), headers=h)).content
                v1 = (await c.get(vin[0].replace(b.base, ""), headers=h)).content
            return dep, vin, d1 == a.read_bytes(), v1 == z.read_bytes()
        finally:
            await b.close()
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        dep, vin, d_ok, v_ok = run(go(Path(d)))
    assert dep[0].endswith("/photos/depop/i_1/1.jpg") and vin[1].endswith("/photos/vinted/i_1/2.jpg")
    assert d_ok and v_ok


def test_the_socket_needs_an_extension_origin_and_the_token():
    async def go():
        b = await _bridge()
        _, w, status = await ws_open(b.port, origin="https://evil.example")
        assert " 403 " in status
        w.close()
        r, w, status = await ws_open(b.port)
        assert " 101 " in status
        ws_send(w, {"type": "hello", "token": "wrong"})
        assert (await ws_recv(r)) == {"type": "refused"} and not b.connected()
        w.close()
        r, w, _ = await ws_open(b.port)
        ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
        welcome = await ws_recv(r)
        assert welcome == {"type": "welcome", "ext_hash": bm.files_hash()} and b.connected()
        w.close()
        await b.close()
        off = await _bridge(ws_enabled=False)                     # the tests' "socket down"
        _, w, status = await ws_open(off.port)
        assert " 403 " in status
        w.close()
        await off.close()
    run(go())


def test_jobs_are_pushed_over_the_socket_and_their_evidence_kept(tmp_path):
    async def go():
        b = await _bridge()
        r, w, _ = await ws_open(b.port)
        ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
        await ws_recv(r)
        shot = tmp_path / "i_1-vinted-x.png"
        job = b.submit("vinted", "publish", {"fields": {"a": 1}, "copy": {}, "price": 85, "photos": []}, shot=shot)
        pushed = await ws_recv(r)
        assert pushed["type"] == "job" and pushed["job"]["job_id"] == job.id and job.handed is not None
        ws_send(w, {"type": "event", "event": "screenshot", "job_id": job.id, "label": "form",
                    "png_b64": base64.b64encode(PNG).decode(), "html": "<p>form</p>", "url": "https://x"})
        ws_send(w, {"type": "event", "event": "ready", "job_id": job.id, "seen": {"title": TITLE}})
        ready = await job.wait(("ready",), 2)
        assert ready["seen"] == {"title": TITLE}
        assert shot.read_bytes() == PNG and shot.with_suffix(".html").read_text(encoding="utf-8") == "<p>form</p>"
        b.command(job, "submit")
        assert (await ws_recv(r)) == {"type": "submit", "job_id": job.id}
        ws_send(w, {"type": "event", "event": "screenshot", "job_id": job.id, "label": "after-publish",
                    "png_b64": base64.b64encode(PNG).decode()})
        ws_send(w, {"type": "event", "event": "result", "job_id": job.id, "url": "https://www.vinted.com/items/1"})
        assert (await job.wait(("result",), 2))["url"].endswith("/items/1") and job.done
        assert (tmp_path / "i_1-vinted-x-after-publish.png").read_bytes() == PNG
        ws_send(w, {"type": "event", "event": "error", "job_id": job.id, "message": "late"})   # a second last word
        await asyncio.sleep(0.1)
        assert job.final["event"] == "result"
        w.close()
        await b.close()
    run(go())


def test_the_extension_s_tab_tidy_is_an_events_row(tmp_path):
    """WO54 (left from WO53: the tidy couldn't be proven from the logs — the Thrift Chrome's renderers went 82 → 40
    and no line said why): background.js's "tidied" event, about no job, over the socket or POST /events, becomes ONE
    `ext_tidied` row {closed, kept, tabs, why} — never a job's event, never breaking the link."""
    db = DB(tmp_path / "state.db")

    async def go():
        b = await _bridge()
        b.on_ext_event = bm.ext_event_logger(db)
        r, w, _ = await ws_open(b.port)
        ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
        await ws_recv(r)
        ws_send(w, {"type": "event", "event": "tidied", "closed": 3, "kept": 4, "tabs": 31,
                    "why": {"idle": 1, "old": 2, "extra": 0}})
        ws_send(w, {"type": "ping"})
        assert (await ws_recv(r)) == {"type": "pong"}                                 # the link goes on
        async with _client(b) as c:                                                   # the alarm's path: POST /events
            out = await c.post("/events", headers={"X-Thrift-Token": TOKEN},
                               json={"event": "tidied", "closed": 0, "kept": 2, "tabs": 9, "why": {"idle": 0}})
            assert out.status_code == 200 and out.json() == {"commands": []}
            await c.post("/events", headers={"X-Thrift-Token": TOKEN}, json={"event": "tidied", "job_id": "x-1"})
            await c.post("/events", headers={"X-Thrift-Token": TOKEN}, json={"event": "step", "name": "photos"})
        b.on_ext_event = lambda ev: 1 / 0                                             # a broken hook: no harm
        async with _client(b) as c:
            assert (await c.post("/events", headers={"X-Thrift-Token": TOKEN},
                                 json={"event": "tidied", "closed": 1})).status_code == 200
        w.close()
        await b.close()
        return b
    b = run(go())
    rows = [json.loads(r["detail"]) for r in db.conn.execute("SELECT detail FROM events WHERE kind='ext_tidied' "
                                                              "ORDER BY rowid")]
    assert rows == [{"closed": 3, "kept": 4, "tabs": 31, "why": {"idle": 1, "old": 2, "extra": 0}},
                    {"closed": 0, "kept": 2, "tabs": 9, "why": {"idle": 0}}]          # a job's id, a step: not these
    assert len(b.ext_events) == 3 and any("ext event: ZeroDivisionError" in x for x in b.log)
    assert bm.ext_event_row({"event": "tidied", "closed": "2", "why": "x" * 300}) == \
        ("ext_tidied", {"closed": 2, "kept": None, "tabs": None, "why": "x" * 200})
    assert bm.ext_event_row({"event": "learned"}) is None
    background = (bm.EXT_DIR / "background.js").read_text(encoding="utf-8")         # every run is told, even empty
    assert re.search(r'await send\(\{ event: "tidied", closed: close\.length, kept: .*, tabs: tabs\.length, why \}\)',
                     background)


def test_a_deploy_that_changes_the_extension_is_announced(tmp_path):
    """The extension reloads itself on a new files hash; the bridge tells it when ext/ changes on disk."""
    import shutil
    ext = tmp_path / "ext"
    shutil.copytree(bm.EXT_DIR, ext)

    async def go():
        b = await bm.Bridge(TOKEN, port=0, ext_dir=ext).start()
        r, w, _ = await ws_open(b.port)
        ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
        first = await ws_recv(r)
        assert first == {"type": "welcome", "ext_hash": bm.files_hash(ext)} and b.announce_files() is False
        (ext / "selectors.json").write_text((ext / "selectors.json").read_text(encoding="utf-8") + "\n",
                                            encoding="utf-8")
        assert b.announce_files() is True and b.announce_files() is False
        again = await ws_recv(r)
        assert again["type"] == "welcome" and again["ext_hash"] != first["ext_hash"]
        w.close()
        await b.close()
    run(go())


def test_an_extension_about_to_reload_gets_no_job_meanwhile(monkeypatch):
    """WO32b: after a deploy the extension reloads as soon as it is welcomed with the new files' hash — a job handed to it
    then would be lost with the reload. Its socket gets none for RELOAD_HOLD; one that stays connected gets it after."""
    monkeypatch.setattr(bm, "RELOAD_HOLD", 0.5)

    async def go():
        b = await _bridge()
        try:
            r, w, _ = await ws_open(b.port)
            ws_send(w, {"type": "hello", "token": TOKEN, "loaded": "the-files-before-the-deploy"})
            assert (await ws_recv(r))["type"] == "welcome"
            job = b.submit("vinted", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
            with pytest.raises((TimeoutError, asyncio.TimeoutError)):
                await ws_recv(r, timeout=0.3)                       # held: it is reloading
            got = await ws_recv(r, timeout=3)                       # still here after the hold: it gets the job
            w.close()                                               # it reloads after all; the new one says it's
            for _ in range(50):                                     # up to date: a job at once
                if not b.sockets:
                    break
                await asyncio.sleep(0.02)
            r2, w2, _ = await ws_open(b.port)
            ws_send(w2, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
            assert (await ws_recv(r2))["type"] == "welcome"
            job2 = b.submit("depop", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
            b.jobs[job.id].final, b.jobs[job.id].done = {"event": "result"}, True     # the first one is over
            b._push()
            got2 = await ws_recv(r2, timeout=1)
            w2.close()
            return got, job, got2, job2
        finally:
            await b.close()
    got, job, got2, job2 = run(go())
    assert got["type"] == "job" and got["job"]["job_id"] == job.id
    assert got2["type"] == "job" and got2["job"]["job_id"] == job2.id


def test_a_job_given_up_on_ignores_late_events():
    async def go():
        b = await _bridge()
        job = b.submit("depop", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
        b.drop(job)
        assert b._event({"event": "result", "job_id": job.id}) == [] and job._events.empty()   # the driver never sees it
        h = {"X-Thrift-Token": TOKEN}
        async with _client(b) as c:
            assert (await c.get("/jobs/next", headers=h)).status_code == 204      # never handed out
        await b.close()
    run(go())


def test_a_job_called_off_is_cancelled_in_the_extension_and_the_next_waits_for_its_end():
    async def go():
        b = await _bridge()
        r, w, _ = await ws_open(b.port)
        ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
        await ws_recv(r)
        first = b.submit("vinted", "publish", {"fields": {}, "copy": {}, "price": 1, "photos": []})
        assert (await ws_recv(r))["job"]["job_id"] == first.id
        second = b.submit("vinted", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
        b.drop(first)                                           # the driver's time is up
        assert (await ws_recv(r)) == {"type": "cancel", "job_id": first.id}
        assert second.handed is None                            # the extension still has Vinted's first in hand
        ws_send(w, {"type": "event", "event": "error", "job_id": first.id, "stage": "cancelled", "message": "x"})
        assert (await ws_recv(r))["job"]["job_id"] == second.id and first._events.empty()
        w.close()
        await b.close()
    run(go())


def test_the_port_taken_is_a_clear_error():
    async def go():
        b = await _bridge()
        with pytest.raises(bm.BridgeError, match="is the poster service running"):
            await bm.Bridge(TOKEN, port=b.port).start()
        await b.close()
    run(go())


def test_the_token_file(tmp_path):
    with pytest.raises(bm.BridgeError, match="mac_setup.sh makes it"):
        bm.read_token(tmp_path / "missing")
    (tmp_path / "short").write_text("abc\n", encoding="utf-8")
    with pytest.raises(bm.BridgeError, match="too short"):
        bm.read_token(tmp_path / "short")
    (tmp_path / "ok").write_text(TOKEN + "\n", encoding="utf-8")
    assert bm.read_token(tmp_path / "ok") == TOKEN and len(bm.new_token()) >= 40


# ---------------------------------------------------------------- the watch

def test_the_watch_starts_the_thrift_chrome_then_says_once():
    """WO32b's watch, as WO49 and WO54 §4 made it: only for work that waits — 2 min after the Thrift Chrome was asked
    for → asked again, 5 → restarted, 10 → one line; only lid-open time counts (live 2026-10-24: the night's maintenance
    wakes added up and the line came the moment the lid opened). With nothing waiting, no extension is a Chrome asleep
    on purpose (quit when idle, or not needed yet): no start, no restart, no line."""
    b = bm.Bridge(TOKEN)
    started, restarted, said = [], [], []
    t0 = b.started
    tick = lambda dt, window=True: b.watch_tick(t0 + dt, window, lambda: started.append(dt), said.append,  # noqa: E731
                                                lambda: restarted.append(dt))
    assert tick(900) is None and started == [] and restarted == [] and said == []    # nothing waits for it
    b.wanted_at = t0 + 1000                                              # a job came at 1000 and no extension took it
    assert tick(1060) is None and started == []
    assert tick(1130, window=False) is None and started == []            # the lid closed: nothing, the clock stops
    assert tick(1200) is None and started == []                          # the lid open again: counted from here
    assert tick(1330) == "chrome started" and started == [1330]
    assert tick(1400) is None and started == [1330]                      # once
    assert tick(1510) == "chrome restarted" and restarted == [1510]
    assert tick(1700) is None and said == []
    assert tick(1810) == "said" and said == [bm.MISSING_LINE]
    assert tick(3000) is None and len(said) == 1 and len(restarted) == 1


def test_open_bridge_says_the_missing_line_once_a_window(tmp_path, monkeypatch):
    s = Settings({"machine_role": "prod", "paths": {"db": str(tmp_path / "state.db")},
                  "bridge": {"token_file": str(tmp_path / "ext_token"), "port": 0}})
    (tmp_path / "ext_token").write_text(TOKEN, encoding="utf-8")
    db = DB(s.path("db"))
    said, started = [], []
    monkeypatch.setattr(notify, "say", said.append)
    monkeypatch.setattr(runner, "start_thrift_chrome", lambda s_: started.append(1) or "ok")
    monkeypatch.setattr(runner.power, "lid_closed", lambda: False)
    monkeypatch.setattr(bm, "WATCH_EVERY", 0.02)
    monkeypatch.setattr(bm, "WAKE_AGAIN", 0.05)
    monkeypatch.setattr(bm, "SAY_AFTER", 0.1)

    async def go():
        for _ in range(2):                            # two poster starts in one window
            ps = {"vinted": ExtensionPoster("vinted")}
            b, task = await runner.open_bridge(s, db, ps)
            assert ps["vinted"].bridge is b and task is not None
            b.submit("vinted", "verify", {"listing_url": "https://www.vinted.com/items/1"})   # WO54 §4: work waits
            await asyncio.sleep(0.4)
            await runner.close_bridge(b, task)
    run(go())
    assert said == [bm.MISSING_LINE] and len(started) == 2
    assert json.loads(db.kv_get(crosslist.EXT_LINK))["connected"] is False
    assert [e["kind"] for e in db.conn.execute("SELECT kind FROM events WHERE kind='thrift_chrome_started'")] == \
        ["thrift_chrome_started"] * 2


def test_no_token_turns_only_the_extension_marketplaces_off(tmp_path, monkeypatch):
    s = Settings({"machine_role": "prod", "bridge": {"token_file": str(tmp_path / "none"), "port": 0}})
    said = []
    monkeypatch.setattr(notify, "say", said.append)
    ps = {"poshmark": object(), "vinted": ExtensionPoster("vinted"), "depop": ExtensionPoster("depop")}
    b, task = run(runner.open_bridge(s, None, ps))
    assert b is None and task is None and list(ps) == ["poshmark"]
    assert said and said[0].startswith("❗ Vinted, Depop off for this run: no extension token")


# ---------------------------------------------------------------- the driver

def _poster(mp, b, selectors_path, fields=None, shop=""):
    p = ExtensionPoster(mp, shop, bridge=b)
    p.fields = fields or (vinted_fields() if mp == "vinted" else depop_fields())
    p.selectors_path = selectors_path
    return p


async def _with_fake(results, mp="vinted", selectors_path=None, fields=None, shop="", dry=False, confirm=None,
                     tmp=None, on_go_ahead=None, progress=None):
    b = await _bridge()
    fake = FakeExtension(b.port, TOKEN, results)
    fake.start()
    await asyncio.wait_for(fake.connected.wait(), 5)
    p = _poster(mp, b, selectors_path, fields, shop)
    p.confirm, p.on_go_ahead, p.progress = confirm, on_go_ahead, progress
    p.fake = fake
    try:
        out = await p.post(None, RENDER, "publish", dry, tmp)
    finally:
        fake.stop()
        await b.close()
    return out, fake, p


def test_a_dry_run_reads_back_and_never_clicks(tmp_path, selectors):
    out, fake, _ = run(_with_fake([Outcome("dryrun", guesses=["brand set to 'J. Crew' (from 'J.Crew')"])],
                                  selectors_path=selectors.path, dry=True, tmp=tmp_path))
    assert out.status == "dryrun" and fake.clicks == 0 and fake.jobs[0]["mode"] == "dry_run"
    assert out.guesses == ["brand set to 'J. Crew' (from 'J.Crew')"]
    assert Path(out.screenshot).read_bytes() == PNG and Path(out.screenshot).name.startswith("i_1-vinted-")
    record = json.loads(Path(out.screenshot).with_suffix(".json").read_text(encoding="utf-8"))
    assert record["diff"] == {} and record["steps"][0]["name"] == "photos"
    job = fake.jobs[0]
    assert job["fields"]["category_id"] == 2955 and job["copy"]["title"] == TITLE and job["price"] == 85
    assert job["photos"][0].endswith("/photos/vinted/i_1/1.jpg")


@pytest.mark.parametrize("mp,key,shown,dry,ok", [
    ("depop", "brand-input", "Halogen", True, False),          # another brand: never (the Alo set's menu offered it)
    ("depop", "brand-input", "Halogen", False, False),         # a publish: cancelled, nothing clicked — it waits
    ("depop", "brand-input", "Other", True, False),            # WO52: a big brand (Tory Burch) is never "Other"
    ("depop", "brand-input", "Tory Burch Sport", True, True),  # ours followed by more words (the one the step took)
    ("depop", "brand-input", "Tory", True, False),             # never a shorter name
    ("depop", "style-input", ["Casual"], True, False),         # Depop's Style: never (the owner, 2026-10-12)
    ("depop", "occasion-input", ["Party"], True, False),       # any other multi-select of Depop's own: empty
    ("vinted", "brand_shown", "H&M", True, False),             # live 2026-10-09: the silk pants read Vinted's own H&M
    ("vinted", "brand_shown", "List without brand", True, False),   # WO52: never for a big brand
    ("vinted", "color", ["Red", "Black"], True, False),        # a colour we didn't ask for
])
def test_the_read_back_takes_only_our_values(tmp_path, selectors, monkeypatch, mp, key, shown, dry, ok):
    """WO36 §4: the brand one of ours or the site's fallback, Depop's Style and every other multi-select only ours —
    else the form fails the diff (the listing waits; a publish is cancelled before any click)."""
    import ext_fake
    real = ext_fake.seen_for
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), key: shown})
    result = Outcome("dryrun") if dry else Outcome("posted")
    out, fake, _ = run(_with_fake([result], mp=mp, selectors_path=selectors.path, dry=dry, tmp=tmp_path))
    assert fake.clicks == 0                                    # the diff comes before any go-ahead
    if ok:
        assert out.status == "dryrun", (out.error, out.diff)
    else:
        assert out.status == "failed" and key in out.diff and out.error.startswith("Mismatch"), out.error


def test_an_optional_value_the_form_did_not_offer_is_expected_absent(tmp_path, selectors, monkeypatch):
    """WO36 §3: the page left out a colour Depop doesn't offer (seen["left"], said in the notes) — the read-back expects
    it absent, never another colour in its place."""
    import ext_fake
    real = ext_fake.seen_for
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), "colour-input": [],
                                                           "left": {"colour-input": ["Red"]}})
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path))
    assert out.status == "dryrun", (out.error, out.diff)
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), "colour-input": ["Black"],
                                                           "left": {"colour-input": ["Red"]}})
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path))
    assert out.status == "failed" and "colour-input" in out.diff


def test_a_read_back_that_differs_fails_the_dry_run(tmp_path, selectors, monkeypatch):
    import ext_fake
    real = ext_fake.seen_for
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), "price": "58"})
    out, fake, _ = run(_with_fake([Outcome("dryrun")], selectors_path=selectors.path, dry=True, tmp=tmp_path))
    assert out.status == "failed" and "price" in out.diff and out.error.startswith("Mismatch")


def test_publish_waits_for_the_steps_to_be_recorded(tmp_path, selectors):
    """The same gate as WO30: until a Mac dry run recorded the Upload button (ext/selectors.json), no publish."""
    out, fake, _ = run(_with_fake([Outcome("posted", url="https://www.vinted.com/items/123")],
                                  selectors_path=selectors.path, tmp=tmp_path))
    assert out.status == "failed" and "after_publish, submit UNVERIFIED" in out.error and fake.clicks == 0
    supervised = SimpleNamespace(calls=0)

    async def yes(fields, site):
        supervised.calls += 1
        return True
    out, fake, _ = run(_with_fake([Outcome("posted", url="https://www.vinted.com/items/123")],
                                  selectors_path=selectors("submit"), confirm=yes, tmp=tmp_path))
    assert out.status == "posted" and out.url == "https://www.vinted.com/items/123" and fake.clicks == 1
    assert supervised.calls == 1 and out.clicked                         # the supervised one needs only the button


def test_publish_clicks_once_and_checks_the_live_page(tmp_path, selectors):
    out, fake, p = run(_with_fake([Outcome("posted", url="https://www.vinted.com/items/4242-red-flats?ref=x")],
                                  selectors_path=selectors(), tmp=tmp_path))
    assert out.status == "posted" and out.url == "https://www.vinted.com/items/4242" and fake.clicks == 1
    assert not any("live check" in n for n in (out.note or "").split("; "))
    assert Path(out.screenshot).name.endswith("-after-publish.png")


def test_the_owner_declining_cancels_without_a_click(tmp_path, selectors):
    async def no(fields, site):
        return False
    out, fake, _ = run(_with_fake([Outcome("posted", url="https://www.vinted.com/items/1")],
                                  selectors_path=selectors(), confirm=no, tmp=tmp_path))
    assert out.status == "cancelled" and fake.clicks == 0 and "confirmation wasn't typed" in out.note


@pytest.mark.parametrize("page,line", [("login", "🔐 Vinted wants you to sign in (screenshot), since "),
                                       ("captcha", "🔐 Vinted wants a person — a CAPTCHA (screenshot), since "),
                                       ("block", "Vinted turned the Mac away for now — I'll try again by myself "
                                                 "later."),
                                       ("verify", "🔐 Vinted wants a person — a check that it's you"),
                                       ("challenge", None)])
def test_a_stop_page_stops_the_site_with_its_own_line(tmp_path, selectors, page, line, monkeypatch):
    """WO56: a sign-in, a CAPTCHA, a code / check page is a human step — ONE private message carrying the stop page's
    own screenshot (the stand-in pictures it, as the content script does), never the group's line; a block page keeps
    its group line and the ⛔; a first "Just a moment" that didn't pass says nothing (it is tried again quietly)."""
    with pytest.raises(AccountBlocked) as e:
        run(_with_fake([AccountBlocked("the page", page=page)], selectors_path=selectors(), tmp=tmp_path))
    assert e.value.page == page
    assert e.value.shot and Path(e.value.shot).read_bytes() == PNG and Path(e.value.shot).stem.endswith(f"-{page}")
    s = Settings({"machine_role": "prod", "paths": {"db": str(tmp_path / "state.db")}})
    db = DB(s.path("db"))
    group, ops, photos = [], [], []
    monkeypatch.setattr(notify, "group", group.append)
    monkeypatch.setattr(notify, "say", ops.append)
    monkeypatch.setattr(notify, "ops", lambda text, **k: ops.append(text) or True)       # WO69: lines with buttons
    monkeypatch.setattr(notify, "ops_photo", lambda path, caption, **k: photos.append((path, caption)))
    crosslist.block(db, "vinted", str(e.value), e.value.page, e.value.shot)
    if page == "block":
        assert group == [line] and photos[0][1].startswith("⛔ Vinted paused")   # WO51 (with the page's picture now)
    elif page == "challenge":
        assert group == [] and ops == [] and photos == [] and crosslist.blocked(db, "vinted")
    else:
        assert group == [] and ops == []
        (path, caption), = photos
        assert caption.startswith(line) and "reply show" in caption and Path(path) == Path(e.value.shot)


@pytest.fixture
def quick(monkeypatch):
    """WO35's waits after the click, scaled down (5 min → 3 s, every 30 s → 0.05 s)."""
    monkeypatch.setattr(ext_driver, "CONFIRM_FOR", 3.0)
    monkeypatch.setattr(ext_driver, "CONFIRM_EVERY", 0.05)


def wardrobe(*items):
    """Vinted's own JSON of the seller's newest items, as the find job hands it (WO35)."""
    return SimpleNamespace(status="posted", source="wardrobe",
                           listings=[{"url": u, "title": t, "text": t, "id": u.rsplit("/", 1)[-1]} for u, t in items])


def test_after_the_click_vinted_s_own_json_confirms_the_exact_title(tmp_path, selectors, quick):
    """A publish that ended on the member page (or anywhere but a listing page): Vinted's JSON of the newest items,
    the EXACT title — never a near one, never two (no guess); never a second click; not found, unconfirmed."""
    found = wardrobe(("https://www.vinted.com/items/78-tory-burch-red-ballet-flats-size-8", f"{TITLE[:-3]}size 8"),
                     ("https://www.vinted.com/items/77-tory-burch-red-ballet-flats", TITLE))
    out, fake, p = run(_with_fake([Outcome("failed", clicked=True, error="landed on the member page"), found],
                                  selectors_path=selectors(), shop="1234", tmp=tmp_path))
    assert out.status == "posted" and out.url == "https://www.vinted.com/items/77" and fake.clicks == 1
    assert [j["mode"] for j in fake.jobs] == ["publish", "find"] and fake.jobs[1]["shop"] == "1234"
    assert fake.jobs[1]["wardrobe"] is True and p.confirmed_in is not None
    two = wardrobe(("https://www.vinted.com/items/77-a", TITLE), ("https://www.vinted.com/items/79-b", TITLE))
    out, fake, p = run(_with_fake([Outcome("failed", clicked=True, error="landed on the member page"), two],
                                  selectors_path=selectors(), shop="1234", tmp=tmp_path))
    assert out.status == "failed" and out.clicked and out.url is None and "checked again later" in out.error
    assert fake.clicks == 1 and "several" in (out.note or "")
    out, fake, _ = run(_with_fake([Outcome("failed", clicked=True, error="no listing page")],
                                  selectors_path=selectors(), tmp=tmp_path))     # no shop configured
    assert out.status == "failed" and out.clicked and [j["mode"] for j in fake.jobs] == ["publish"]


def test_vinted_an_item_that_shows_up_only_after_2_minutes_is_found_no_question(tmp_path, selectors, quick):
    """WO35: Vinted's JSON doesn't list the new item at once — looked at again every 30 s for 5 minutes (scaled)."""
    empty = wardrobe()
    found = wardrobe(("https://www.vinted.com/items/77-tory", TITLE))
    out, fake, _ = run(_with_fake([Outcome("failed", clicked=True, error="landed"), empty, empty, empty, found],
                                  selectors_path=selectors(), shop="1234", tmp=tmp_path))
    assert out.status == "posted" and out.url == "https://www.vinted.com/items/77" and fake.clicks == 1
    assert [j["mode"] for j in fake.jobs] == ["publish", "find", "find", "find", "find"]


def test_vinted_another_item_s_listing_is_never_taken_for_this_one(tmp_path, selectors, quick):
    async def go():
        b = await _bridge()
        fake = FakeExtension(b.port, TOKEN, [Outcome("failed", clicked=True, error="landed"), wardrobe(
            ("https://www.vinted.com/items/91-x", TITLE), ("https://www.vinted.com/items/77-y", TITLE))])
        fake.start()
        await asyncio.wait_for(fake.connected.wait(), 5)
        p = _poster("vinted", b, selectors(), shop="1234")
        p.held = {"https://www.vinted.com/items/91"}            # recorded for another item
        try:
            return await p.post(None, RENDER, "publish", False, tmp_path)
        finally:
            fake.stop()
            await b.close()
    out = run(go())
    assert out.status == "posted" and out.url == "https://www.vinted.com/items/77"


def test_a_form_the_site_refused_is_looked_up_once_and_is_a_plain_failure(tmp_path, selectors, quick):
    """WO35, live 2026-10-09: Upload refused ("Fill in brand to continue") — one look at Vinted's own data: absent →
    a plain failure (retried next window), no question, no 5-minute wait; there after all → posted."""
    refused = SimpleNamespace(status="failed", clicked=True, url=None, page="form", guesses=[],
                              error="refused: Fill in brand to continue")
    out, fake, _ = run(_with_fake([refused, wardrobe()], selectors_path=selectors(), shop="1234", tmp=tmp_path))
    assert out.status == "failed" and not out.clicked and out.error == ("Vinted refused the form: Fill in brand to "
                                                                          "continue")
    assert [j["mode"] for j in fake.jobs] == ["publish", "find"] and fake.clicks == 1
    found = wardrobe(("https://www.vinted.com/items/77-tory", TITLE))
    out, fake, _ = run(_with_fake([refused, found], selectors_path=selectors(), shop="1234", tmp=tmp_path))
    assert out.status == "posted" and out.url == "https://www.vinted.com/items/77"


def test_still_the_sell_form_after_the_click_is_a_refusal_never_unconfirmed(tmp_path, selectors, quick):
    """WO39, live 2026-10-16 (the Sam Edelman, twice): Upload left the tab on /items/new with no error in sight — that
    is a refusal, said with what the form showed, one look at Vinted's data, ONE click; never "posted but unconfirmed"
    (which had led to a second post by itself)."""
    kept = SimpleNamespace(status="failed", clicked=True, url=None, page="form", guesses=[],
                           error="not a listing page: https://www.vinted.com/items/new")
    out, fake, _ = run(_with_fake([kept, wardrobe()], selectors_path=selectors(), shop="1234", tmp=tmp_path))
    assert out.status == "failed" and not out.clicked and fake.clicks == 1
    assert out.error == "Vinted refused the form: it kept the sell form (not a listing page: https://www.vinted.com/items/new)"
    assert [j["mode"] for j in fake.jobs] == ["publish", "find"]


DEPOP_SLUG = "https://www.depop.com/products/exampl3shopname-tory-burch-red-ballet-2191/"


def test_depop_the_success_page_names_the_listing_and_its_manage_page_shows_our_sku(tmp_path, selectors, quick):
    """WO35: Post lands on /products/create/success/?productId=… whose View listing is the new /manage/ page — the
    address is taken from it and the SKU there must be our item id."""
    landed = Outcome("posted", url=DEPOP_SLUG + "manage/", clicked=True)
    out, fake, p = run(_with_fake([landed, SimpleNamespace(status="posted", skus=["i_1"], body="")], mp="depop",
                                  selectors_path=selectors(), shop="exampleshopname", tmp=tmp_path))
    assert out.status == "posted" and out.url == DEPOP_SLUG and fake.clicks == 1
    assert [j["mode"] for j in fake.jobs] == ["publish", "verify"]
    assert fake.jobs[1]["listing_url"] == DEPOP_SLUG + "manage/" and "SKU" not in (out.note or "")
    out, fake, p = run(_with_fake([landed, SimpleNamespace(status="posted", skus=["i_999"], body="")], mp="depop",
                                  selectors_path=selectors(), shop="exampleshopname", tmp=tmp_path))
    assert out.status == "posted" and "is i_999, not i_1" in out.note      # Depop named it: live — said, not re-posted


def test_depop_the_landing_after_70_seconds_is_still_taken_no_question(tmp_path, selectors, quick, monkeypatch):
    """WO35: the driver waits for the landing well past the old minute (scaled: the landing after 0.7 s; the
    extension's own wait is 3 minutes, background.js AFTER_CLICK_MS)."""
    late = SimpleNamespace(status="posted", url=DEPOP_SLUG + "manage/", clicked=True, delay=0.7, error=None,
                           guesses=[])
    out, fake, _ = run(_with_fake([late, SimpleNamespace(status="posted", skus=["i_1"], body="")], mp="depop",
                                  selectors_path=selectors(), shop="exampleshopname", tmp=tmp_path))
    assert out.status == "posted" and out.url == DEPOP_SLUG and "find" not in [j["mode"] for j in fake.jobs]
    js = (bm.EXT_DIR / "background.js").read_text(encoding="utf-8")
    assert int(re.search(r"const AFTER_CLICK_MS = (\d+);", js).group(1)) >= 180000
    assert ext_driver.AFTER_CLICK_MIN > 180


def test_depop_a_scrambled_username_in_the_address_is_still_found_by_the_title_and_the_sku(tmp_path, selectors, quick):
    """WO35: Depop changes one character of the username in every product address (exampl3shopname…): the shop's
    listings are matched by the title's words after it, then the SKU on /manage/ decides."""
    shop = SimpleNamespace(status="posted", listings=[
        {"url": "https://www.depop.com/products/exampleshopncme-levis-501-cutoff-denim-ed56/", "text": ""},
        {"url": DEPOP_SLUG, "text": ""}])
    out, fake, _ = run(_with_fake([Outcome("failed", clicked=True, error="no listing page"), shop,
                                   SimpleNamespace(status="posted", skus=["i_1"], body="")], mp="depop",
                                  selectors_path=selectors(), shop="exampleshopname", tmp=tmp_path))
    assert out.status == "posted" and out.url == DEPOP_SLUG and fake.clicks == 1
    assert [j["mode"] for j in fake.jobs] == ["publish", "find", "verify"]
    assert fake.jobs[2]["listing_url"] == DEPOP_SLUG + "manage/"


def test_depop_a_listing_whose_sku_isn_t_ours_is_never_taken(tmp_path, selectors, quick):
    shop = SimpleNamespace(status="posted", listings=[{"url": DEPOP_SLUG, "text": ""}])
    out, fake, _ = run(_with_fake([Outcome("failed", clicked=True, error="no listing page"), shop,
                                   SimpleNamespace(status="posted", skus=["i_261004_dd0c98"], body="")], mp="depop",
                                  selectors_path=selectors(), shop="exampleshopname", tmp=tmp_path))
    assert out.status == "failed" and out.clicked and out.url is None and fake.clicks == 1


def test_the_title_words_of_an_address_never_include_the_username():
    assert ext_driver.slug_words("https://www.depop.com/products/example9hopname-levis-501-distressed-denim-cutoff-e832/")\
        == ["levis", "501", "distressed", "denim", "cutoff"]
    assert ext_driver.slug_matches("https://www.depop.com/products/example9hopname-levis-501-distressed-denim-cutoff-e832/",
                                   "Levi's 501 Distressed Denim Cutoff Shorts Light Wash size 26")
    assert not ext_driver.slug_matches(
        "https://www.depop.com/products/exampl3shopname-levis-501-distressed-denim-cut-off-2191/",
        "Levi's 501 Distressed Denim Cutoff Shorts Light Wash size 26")
    assert ext_driver.slug_matches("https://www.depop.com/products/exampleshfpname-solid-striped-white-knit-ec29/",
                                   "Solid & Striped White Knit Crop Top & Flare Pants 2-Piece Set size M")
    assert ext_driver.slug_matches("https://www.depop.com/products/exampleshotname-mng-mango-knit-cardigan-5e9a/",
                                   "MNG (Mango) Knit Cardigan & Wide Leg Pants Tan Geometric 2-Piece Set size S")


def test_a_job_no_extension_takes_is_given_up_before_anything_opens(tmp_path, selectors, monkeypatch):
    monkeypatch.setattr(bm, "PICKUP_TIMEOUT", 0.3)

    async def go():
        b = await _bridge()
        p = _poster("vinted", b, selectors.path)
        try:
            with pytest.raises(PosterError, match="didn't take the job"):
                await p.post(None, RENDER, "publish", True, tmp_path)
            assert not b.queue
        finally:
            await b.close()
    run(go())


# ---------------------------------------------------------------- WO32b: progress, the go-ahead, the connect

def test_the_progress_reaches_the_cli_line_by_line(tmp_path, selectors):
    """What the owner sees at the terminal while the form fills: the tab, the photos, each field, the time it took."""
    lines = []
    out, fake, p = run(_with_fake([Outcome("dryrun")], selectors_path=selectors.path, dry=True, tmp=tmp_path,
                                  progress=lines.append))
    assert out.status == "dryrun"
    assert lines == ["tab opened", "photos 1/1", "title ✓", "description ✓", "category ✓", "price ✓",
                     "filled in 1.2 s"]
    assert p.lines == lines and p.fill_seconds == 1.2
    record = json.loads(Path(out.screenshot).with_suffix(".json").read_text(encoding="utf-8"))
    assert record["steps"][0] == {"name": "photos", "ok": True, "detail": "1/1 shown", "clicked": None, "ms": 120}


def test_the_row_is_taken_only_at_the_go_ahead(tmp_path, selectors):
    """WO32b: the row becomes 'posting' (on_go_ahead) after POST and right before the one click — and a row that can't
    be taken then is never clicked."""
    order = []

    async def post_typed(fields, site):
        order.append("POST")
        return True

    def take():
        order.append("taken")
        return True
    out, fake, _ = run(_with_fake([Outcome("posted", url="https://www.vinted.com/items/123")],
                                  selectors_path=selectors("submit"), confirm=post_typed, tmp=tmp_path,
                                  on_go_ahead=take))
    assert out.status == "posted" and fake.clicks == 1 and order == ["POST", "taken"]
    assert [c["type"] for c in fake.commands] == ["submit"]
    out, fake, _ = run(_with_fake([Outcome("posted", url="https://www.vinted.com/items/123")],
                                  selectors_path=selectors("submit"), confirm=post_typed, tmp=tmp_path,
                                  on_go_ahead=lambda: False))
    assert out.status == "failed" and not out.clicked and fake.clicks == 0 and "couldn't be taken" in out.error
    assert [c["type"] for c in fake.commands] == ["cancel"]


def test_a_form_that_went_away_before_post_is_never_clicked(tmp_path, selectors):
    """The owner closed the tab (or the extension ended the job) while the terminal waited for POST: no go-ahead,
    nothing taken, nothing clicked."""
    taken = []
    box = {}

    async def post_after_the_tab_closed(fields, site):
        fake = box["p"].fake
        fake.event(fake.writer, event="error", job_id=fake.jobs[-1]["job_id"], stage="tab_closed", page="unknown",
                   message="the job's tab was closed")
        await fake.writer.drain()
        await asyncio.sleep(0.3)
        return True

    async def go():
        b = await _bridge()
        fake = FakeExtension(b.port, TOKEN, [Outcome("posted", url="https://www.vinted.com/items/123")])
        fake.start()
        await asyncio.wait_for(fake.connected.wait(), 5)
        p = _poster("vinted", b, selectors("submit"))
        p.fake, box["p"] = fake, p
        p.confirm, p.on_go_ahead = post_after_the_tab_closed, lambda: taken.append(1) or True
        try:
            return await p.post(None, RENDER, "publish", False, tmp_path), fake
        finally:
            fake.stop()
            await b.close()
    out, fake = run(go())
    assert out.status == "failed" and not out.clicked and fake.clicks == 0 and taken == []
    assert "went away before the go-ahead (the job's tab was closed)" in out.error


def test_a_ctrl_c_calls_the_job_off_in_the_extension_before_it_ends(tmp_path, selectors):
    """A Ctrl+C while the terminal waits for POST: the job is cancelled in the extension (it closes the tab) and its
    last word is awaited before the CLI goes — never a click."""
    async def ctrl_c(fields, site):
        raise asyncio.CancelledError

    async def go():
        b = await _bridge()
        fake = FakeExtension(b.port, TOKEN, [Outcome("posted", url="https://www.vinted.com/items/123")])
        fake.start()
        await asyncio.wait_for(fake.connected.wait(), 5)
        p = _poster("vinted", b, selectors("submit"))
        p.confirm = ctrl_c
        try:
            with pytest.raises(asyncio.CancelledError):
                await p.post(None, RENDER, "publish", False, tmp_path)
            return fake, list(b.jobs.values())[0]
        finally:
            fake.stop()
            await b.close()
    fake, job = run(go())
    assert [c["type"] for c in fake.commands] == ["cancel"] and fake.clicks == 0
    assert job.final and job.final["message"] == "cancelled"            # its end came back before post() returned


def test_why_no_extension_is_connected():
    """The CLI's reason after 30 s: a token refused, the Thrift Chrome not running, or an extension that never
    knocked."""
    async def go():
        b = await _bridge()
        try:
            never, not_running = b.why_missing(chrome_running=True), b.why_missing(chrome_running=False)
            r, w, _ = await ws_open(b.port)
            ws_send(w, {"type": "hello", "token": "not-the-token-" + "q" * 20})
            assert (await ws_recv(r))["type"] == "refused"
            w.close()
            refused = b.why_missing(chrome_running=True)
            async with _client(b) as c:
                await c.get("/jobs/next", headers={"X-Thrift-Token": TOKEN})     # the right token: not refused now
            return never, not_running, refused, b.why_missing(chrome_running=True)
        finally:
            await b.close()
    never, not_running, refused, later = run(go())
    assert "never knocked" in never and "chrome://extensions" in never
    assert "isn't running" in not_running and "services.sh start chrome" in not_running
    assert "token the bridge refused" in refused and "ext_token" in refused
    assert "refused" not in later


def test_the_cli_waits_seconds_for_the_extension_and_says_why_it_isnt_there(monkeypatch):
    monkeypatch.setattr(runner, "thrift_chrome_running", lambda: False)

    async def go():
        b = await _bridge()
        said = []
        try:
            fake = FakeExtension(b.port, TOKEN, [Outcome("dryrun")])
            fake.start()
            took = await runner.connect_extension(b, _poster("vinted", b, None), said.append)
            fake.stop()
            await asyncio.sleep(0.2)
            b.last_seen, b.sockets = None, set()                       # gone again
            with pytest.raises(RuntimeError, match="isn't running"):
                await runner.connect_extension(b, _poster("vinted", b, None), said.append, first=0.3, then=0.3)
        finally:
            await b.close()
        return took, said
    took, said = run(go())
    assert took < 5 and said[0] == "Waiting for the Thrift Chrome extension…" and said[1].startswith(
        "  extension connected (")
    assert said[3] == ("  not yet: the Thrift Chrome isn't running — start it: bash ~/thrift-agent/deploy/services.sh "
                       "start chrome")


def test_a_job_past_three_minutes_fails_with_nothing_submitted(tmp_path, selectors, monkeypatch):
    assert bm.JOB_TIMEOUT == 180.0                                       # WO32b: 3 minutes, not 6
    monkeypatch.setattr(bm, "JOB_TIMEOUT", 0.5)

    async def go():
        b = await _bridge()
        r, w, _ = await ws_open(b.port)
        ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
        await ws_recv(r)
        p = _poster("vinted", b, selectors())
        out = await p.post(None, RENDER, "publish", False, tmp_path)       # the extension takes it, then nothing
        w.close()
        await b.close()
        return out
    out = run(go())
    assert out.status == "failed" and "wasn't done in" in out.error and not out.clicked


def test_a_vinted_take_down_that_meets_page_not_found_is_gone_already_never_a_failure(tmp_path, selectors):
    """Live 2026-11-27 1:15–1:19 AM (the Moncler snowsuit, sold on Depop): Vinted's address for it answered "Page not
    found"; three take-downs failed "no Hide button" and thrift-api asked the group to mark it sold there. The page's
    own answer `gone` is the take-down's "gone already" (None → the task `not_found`, the row delisted)."""
    async def go():
        b = await _bridge()
        try:
            p = _poster("vinted", b, selectors("hide"))
            asked = []

            async def job(mode, payload, timeout, shot=None):
                asked.append((mode, payload["listing_url"]))
                return {"event": "result", "delisted": False, "gone": True, "url": payload["listing_url"]}
            p._job = job
            assert await p.delist("https://www.vinted.com/items/10734795051") is None
            assert asked == [("delist", "https://www.vinted.com/items/10734795051")]
            assert any("Page not found" in n for n in p.notes)
        finally:
            await b.close()
    asyncio.run(go())


def test_check_login_verify_and_delist(tmp_path, selectors):
    async def go():
        b = await _bridge()
        fake = FakeExtension(b.port, TOKEN, [SimpleNamespace(status="ok", body=f"{TITLE}\n$85.00")])
        fake.start()
        await asyncio.wait_for(fake.connected.wait(), 5)
        p = _poster("vinted", b, selectors.path)
        assert await p.check_login() == "form"
        await p.verify_live(None, "https://www.vinted.com/items/55-flats", RENDER)
        with pytest.raises(PosterError, match="delisting isn't recorded yet .hide UNVERIFIED"):
            await p.delist("https://www.vinted.com/items/55")
        p.selectors_path = selectors("hide")
        assert await p.delist("https://www.vinted.com/items/55-flats") is True
        assert [j["mode"] for j in fake.jobs] == ["check_login", "verify", "delist"]
        assert fake.jobs[2]["listing_url"] == "https://www.vinted.com/items/55"
        fake.results = [SimpleNamespace(status="ok", body="Some other page")]
        with pytest.raises(PosterError, match="doesn't show the title"):
            await p.verify_live(None, "https://www.vinted.com/items/55", RENDER)
        fake.results = [AccountBlocked("logged out", page="login")]
        with pytest.raises(AccountBlocked):
            await p.check_login()
        fake.stop()
        await b.close()
    run(go())


def test_the_job_payload_for_depop(tmp_path, selectors):
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path))
    job = fake.jobs[0]
    assert out.status == "dryrun" and job["site"] == "depop"
    assert job["copy"] == {"title": TITLE, "description": f"{TITLE}\n\nRed flats.\n\n#toryburch"}
    assert job["fields"]["category"] == "Women > Footwear > Ballet shoes" and job["fields"]["shipping"] == "Depop Shipping"
    assert job["fields"]["brand_typed"] == "Tory Burch"
    assert job["fields"]["gender"] is None                    # a Women's category: no Gender on the form


def test_a_kids_items_gender_goes_into_the_depop_job(tmp_path, selectors):
    """Live 2026-11-28 10:05 AM (the Zara girls tie top's relist): the job carried no gender, the page pressed its
    fallback "Unisex", and the read-back — rightly — wanted "Girls": nothing was posted. The item's own goes."""
    f = depop_fields()
    f.category, f.gender = "Kids > Tops > Blouses", "Girls"
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path, fields=f))
    assert fake.jobs[0]["fields"]["gender"] == "Girls"


def test_a_result_is_recorded_in_listings(tmp_path, selectors, monkeypatch):
    """run_cross with the extension driver: the row taken ('posting'), the result recorded posted with its address."""
    s = Settings({"machine_role": "prod", "paths": {k: str(tmp_path / k) for k in ("failed", "control")} |
                  {"db": str(tmp_path / "state.db")},
                  "poster": {"dry_run": False, "autopublish_confirmed": True},
                  "schedule": {"timezone": "America/New_York", "daily_cap": 25},
                  "marketplaces": {"vinted": {"enabled": True, "autopublish": True}}})
    db = DB(s.path("db"))
    bid = db.add_batch("share", 1)
    iid = db.add_item(bid, 1, "work/1")
    db.set_item(iid, status="posted", owner_price=85,
                renders={"poshmark": RENDER.model_copy(update={"marketplace": "poshmark", "sku": iid}).model_dump()})
    db.upsert_listing(iid, "vinted", status="queued", price=85)
    monkeypatch.setattr(runner, "map_fields", lambda mp, view: vinted_fields())
    monkeypatch.setattr(runner.ItemView, "from_row", classmethod(lambda cls, it: SimpleNamespace()))
    monkeypatch.setattr(notify, "ops_photo", lambda *a: None)
    monkeypatch.setattr(notify, "say", lambda *a: None)

    async def go():
        b = await _bridge()
        fake = FakeExtension(b.port, TOKEN, [Outcome("posted", url="https://www.vinted.com/items/9001-flats")])
        fake.start()
        await asyncio.wait_for(fake.connected.wait(), 5)
        p = ExtensionPoster("vinted", bridge=b)
        p.selectors_path = selectors()
        out = await runner.run_cross(s, db, {"vinted": p}, None, iid, "vinted", dry=False)
        fake.stop()
        await b.close()
        return out
    out = run(go())
    row = db.listing(iid, "vinted")
    assert out.status == "posted" and row["status"] == "posted" and row["url"] == "https://www.vinted.com/items/9001"
    assert row["listing_id"] == "9001" and row["attempts"] == 1 and json.loads(row["fields_json"])["category_id"] == 2955


# ---------------------------------------------------------------- the settings, the daily window, the stub

def test_the_driver_setting_and_what_the_window_waits_for(tmp_path):
    s = Settings({"machine_role": "prod", "paths": {"db": str(tmp_path / "state.db")},
                  "marketplaces": {"depop": {"enabled": True}, "vinted": {"enabled": True, "driver": "playwright"}}})
    db = DB(s.path("db"))
    assert crosslist.driver(s, "depop") == "extension" and crosslist.driver(s, "vinted") == "playwright"
    assert crosslist.reachable(s, db) == ["vinted"]                      # no extension seen yet: Depop waits
    db.kv_set(crosslist.EXT_LINK, json.dumps({"connected": True}))
    assert crosslist.reachable(s, db) == ["depop", "vinted"]
    s.data["marketplaces"]["vinted"]["driver"] = "api"
    with pytest.raises(ValueError, match="marketplaces.vinted.driver must be one of extension, playwright"):
        crosslist.driver(s, "vinted")


def test_alert_lines_read_the_reason_when_no_page_is_given():
    assert crosslist.alert_kind("Depop: not logged in in the poster profile") == "login"
    assert crosslist.alert_kind("Vinted: a verification (first listing / account check) is asked") == "verify"
    assert crosslist.alert_kind("Depop: the site turned the poster's browser away (HTTP 403: …)") == "block"
    assert crosslist.alert_kind("Vinted: a CAPTCHA is shown") == "captcha"
    assert crosslist.alert_kind("anything", "block") == "block"


def test_the_depop_api_stub_builds_the_request_and_sends_nothing(monkeypatch):
    req = product_request(depop_fields(), "i_1", ["https://blob.example/1.jpg"])
    body = req["body"]
    assert req["method"] == "PUT" and req["path"] == "/api/v1/products/i_1"
    assert body["department"] == "womenswear" and body["group"] == "footwear" and body["product_type"]
    assert body["size"] == "US 7.5" and body["pictures"] == [{"url": "https://blob.example/1.jpg"}]
    assert body["price"] == {"amount": "85.00", "currency": "USD"}
    p = DepopApiPoster()
    assert p.available() is False and p.driver == "api"
    monkeypatch.delenv("DEPOP_API_KEY", raising=False)
    with pytest.raises(PosterError, match="DEPOP_API_KEY isn't set"):
        run(p.post(None, RENDER, "publish", False, Path(".")))
    monkeypatch.setenv("DEPOP_API_KEY", "k")
    with pytest.raises(PosterError, match="nothing was sent"):
        run(p.post(None, RENDER, "publish", False, Path(".")))


def test_a_catalog_refresh_never_takes_the_poster_profile_to_an_extension_site(tmp_path, monkeypatch):
    s = Settings({"marketplaces": {"depop": {"enabled": True, "driver": "playwright"}, "vinted": {"enabled": True}}})
    ran, said = [], []

    async def refresh_run(s_, db, ctx, mps):
        ran.append(mps)
    monkeypatch.setattr(runner.refresh, "run", refresh_run)
    monkeypatch.setattr(notify, "say", said.append)
    run(runner._refresh(s, None, None, ["depop", "vinted"]))
    assert ran == [["depop"]] and "not for Vinted" in said[0]


# ---------------------------------------------------------------- the files

def test_the_manifest_asks_for_what_wo32_lists_and_the_capture():
    m = json.loads((bm.EXT_DIR / "manifest.json").read_text(encoding="utf-8"))
    assert m["manifest_version"] == 3 and m["background"] == {"service_worker": "background.js"}
    assert m["permissions"] == ["storage", "alarms", "tabs", "scripting"]
    # "<all_urls>" only because chrome.tabs.captureVisibleTab requires it (the owner's choice, WO32): the content
    # scripts still run on the two sites only.
    assert m["host_permissions"] == ["https://www.vinted.com/*", "https://www.depop.com/*", "http://127.0.0.1:8765/*",
                                     "<all_urls>"]
    assert [cs["matches"] for cs in m["content_scripts"]] == [["https://www.vinted.com/*"], ["https://www.depop.com/*"]]
    assert not {"optional_permissions", "externally_connectable", "web_accessible_resources"} & set(m)


def test_the_extension_is_plain_js_without_third_party_code():
    files = sorted(str(p.relative_to(bm.EXT_DIR)).replace("\\", "/") for p in bm.EXT_DIR.rglob("*") if p.is_file())
    assert files == sorted(bm.EXT_FILES)                                   # nothing else shipped, no build output
    background = (bm.EXT_DIR / "background.js").read_text(encoding="utf-8")
    listed = re.search(r"const FILES = \[(.*?)\];", background, re.S).group(1)
    assert re.findall(r'"([^"]+)"', listed) == list(bm.EXT_FILES)          # the reload hash: the same files, same order
    for name in bm.EXT_FILES:
        text = (bm.EXT_DIR / name).read_text(encoding="utf-8")
        assert "import " not in text.split("\n", 1)[0] and "chrome.debugger" not in text and "eval(" not in text
    assert 'ws://127.0.0.1:8765/ext' in background and "captureVisibleTab" in background
    assert len(bm.files_hash()) == 64


def test_the_thrift_chrome_launch_agent():
    """WO54 §4 (live 2026-11-09: the Thrift Chrome open since 1 AM, old pages restored, 9.6 GB on her 8 GB laptop): its
    LaunchAgent never starts it by itself — RunAtLoad false, no KeepAlive — and runs deploy/chrome_cross.sh, which
    sets the last session aside and opens Chrome with no window and no page; the WO28 switches stay."""
    plist = plistlib.loads((ROOT / "deploy" / "com.thrift.chrome-cross.plist").read_bytes())
    assert plist["Label"] == "com.thrift.chrome-cross" and plist["RunAtLoad"] is False
    assert "KeepAlive" not in plist                                       # a quit (ours, a crash, hers) stays quit
    assert plist["ProgramArguments"] == ["/bin/bash", "__HOME__/thrift-agent/deploy/chrome_cross.sh"]
    script = (ROOT / "deploy" / "chrome_cross.sh").read_text(encoding="utf-8")
    assert 'PROFILE="$HOME/thrift/chrome-cross"' in script
    launch = script[script.index('\nexec "$CHROME"'):]
    for flag in ('--user-data-dir="$PROFILE"', "--no-first-run", "--no-default-browser-check", "--no-startup-window",
                 "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
                 "--disk-cache-size=268435456"):                          # WO53 §5: the cache capped
        assert flag in launch
    for forbidden in ("--remote-debugging", "--enable-automation", "--load-extension", "--headless",
                      "--restore-last-session", "http"):                  # WO54: no old pages, no start page
        assert forbidden not in launch
    assert 'mv "$PROFILE/Default/Sessions" "$PROFILE/Default/Sessions.last"' in script    # never a restored session
    services = (ROOT / "deploy" / "services.sh").read_text(encoding="utf-8")
    assert 'echo "com.thrift.chrome-cross"' in services and "for svc in worker poster chrome" in services
    setup = (ROOT / "deploy" / "mac_setup.sh").read_text(encoding="utf-8")
    assert 'if [ ! -s "$TOKEN_FILE" ]' in setup and 'chmod 600 "$TOKEN_FILE"' in setup
    assert "com.thrift.chrome-cross.plist" in setup
    deploy = (ROOT / "deploy" / "mac_deploy.sh").read_text(encoding="utf-8")
    assert "services.sh load chrome" in deploy and "services.sh start chrome" not in deploy   # loaded, never started


def test_verified_steps_carry_their_evidence_and_the_publish_gate_stays_closed():
    """A step is marked verified only with what the live run showed ("seen"); the publish steps (the button, the page
    after it) stay UNVERIFIED until a run proves them — no publish before that (WO32 §1)."""
    data = ext_driver.selectors()
    for site in ("vinted", "depop"):
        for name, step in [*data[site]["steps"].items(), *data[site]["pages"].items()]:
            if step.get("verified"):
                assert step.get("seen"), f"{site} {name}: verified without its evidence"
        # The live dry runs (2026-10-06) recorded the forms and their one publish button: the owner's supervised publish
        # may go; the unattended loop waits for a real publish to record the page after the click — Depop's first
        # supervised publish recorded it (2026-10-07, WO32b), Vinted's too (2026-10-08, WO33: the member page and its
        # "Item listed" dialog, Later pressed).
        assert not (ext_driver.PUBLISH_NEEDS & ext_driver.unverified(site))
        assert not (ext_driver.AUTOPUBLISH_NEEDS & ext_driver.unverified(site))
        assert data[site]["pages"]["login"]["verified"]


# ---------------------------------------------------------------- WO37: a live listing's cover, on its edit page

def test_a_photo_key_is_the_same_on_the_edit_page_and_the_listing_page():
    from thrift_agent.post.ext_driver import photo_key
    assert photo_key("https://media-photos.depop.com/b1/44365321/4936092927_d27fe749c50e44e29dc818a9bb487a7b/P2.jpg")         == photo_key("https://media-photos.depop.com/b1/44365321/4936092927_d27fe749c50e44e29dc818a9bb487a7b/P0.jpg")
    assert photo_key("https://images1.vinted.net/tc/02_00e33_QLtcBw6QonTpbB2WTW96KVpu/f800/1791854236.webp?s=ce7")         == photo_key("https://images1.vinted.net/t/02_00e33_QLtcBw6QonTpbB2WTW96KVpu/f800/1791854236.webp?s=db4")


@pytest.mark.parametrize("after,ok", [
    (["c", "a", "b", "d"], True),                     # photo 3 first, the rest in their order
    (["c", "b", "a", "d"], False),                    # the rest shuffled
    (["a", "b", "c", "d"], False),                    # nothing moved
    (["c", "a", "b"], False),                         # one lost
])
def test_the_new_order_must_be_the_old_one_with_that_photo_first(after, ok):
    from thrift_agent.post.ext_driver import cover_moved
    assert cover_moved(["a", "b", "c", "d"], after, 2) is ok


async def _cover_with_fake(results, mp="depop", dry=False, photo=2, count=6):
    b = await _bridge()
    fake = FakeExtension(b.port, TOKEN, results)
    fake.start()
    await asyncio.wait_for(fake.connected.wait(), 5)
    p = _poster(mp, b, None)
    url = ("https://www.depop.com/products/examplushopname-ugg-new-chestnut-shearling-platform-87d9/" if mp == "depop"
           else "https://www.vinted.com/items/10356580141")
    try:
        out = await p.set_cover(url, photo, count, dry=dry)
    finally:
        fake.stop()
        await b.close()
    return out, fake


@pytest.mark.parametrize("mp,edit", [
    ("depop", "https://www.depop.com/products/edit/examplushopname-ugg-new-chestnut-shearling-platform-87d9/"),
    ("vinted", "https://www.vinted.com/items/10356580141/edit")])
def test_a_cover_dry_run_never_saves_and_a_fix_saves_once(mp, edit):
    out, fake = run(_cover_with_fake([Outcome("posted")], mp=mp, dry=True))
    assert out["ok"] and not out["saved"] and fake.clicks == 0
    assert fake.jobs[0]["mode"] == "cover" and fake.jobs[0]["edit_url"] == edit and fake.jobs[0]["from"] == 2
    out, fake = run(_cover_with_fake([Outcome("posted")], mp=mp))
    assert out["ok"] and out["saved"] and fake.clicks == 1, out


def test_an_order_that_isnt_the_planned_one_is_never_saved():
    out, fake = run(_cover_with_fake([Outcome("posted", note="wrong")]))
    assert not out["ok"] and not out["saved"] and fake.clicks == 0
    assert "nothing saved" in out["error"] and fake.commands[-1]["type"] == "cancel"
    out, fake = run(_cover_with_fake([Outcome("failed", error="stuck")]))
    assert not out["ok"] and not out["saved"] and fake.clicks == 0


def test_a_change_the_site_refuses_is_reported_as_nothing_saved():
    """Live 2026-10-13 (the Tory loafers on Depop): the edit form came up with required fields empty and refused the
    Save — the report must say nothing was saved (it had said "it WAS saved")."""
    out, fake = run(_cover_with_fake([Outcome("posted", note="refused")]))
    assert fake.clicks == 1 and not out["ok"] and not out["saved"], out
    assert out["error"].startswith("Depop refused the change (Category: This field is required")
    assert out["error"].endswith("nothing saved")


def test_a_package_size_the_menu_lacked_is_read_back_as_the_one_the_page_chose(tmp_path, selectors, monkeypatch):
    """WO45 (live 2026-10-18, the Polo tee, three times): Depop's menu offered no "Extra small"; the page takes the
    smallest bigger size it offers and reports it as `package_choice`. 2026-10-22: a page that reports no choice and
    shows a bigger size than ours (Depop's own, landed after every look — the dress i_261021_93bd13) passes too, with
    no note: a size the form shows is never a failure."""
    import ext_fake
    real = ext_fake.seen_for
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), "package": "Medium", "package_choice": "Medium"})
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path))
    assert out.status == "dryrun", (out.error, out.diff)
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), "package": "Medium"})
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path))
    assert out.status == "dryrun", (out.error, out.diff)                 # the plan was Small: Depop's Medium is fine
    assert "below the plan" not in (out.note or "")


def test_a_package_size_below_the_plan_is_no_failure_but_a_note(tmp_path, selectors, monkeypatch):
    """2026-10-22 (the owner, after three listings stopped by the package race in five days): the form showing a
    package size under the plan's — Depop's own choice landed after the page's last look — passes the read-back; a
    dry run notes it (a publish says it at the click, through the page's note event); an empty one still fails."""
    import ext_fake
    real = ext_fake.seen_for
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), "package": "Extra smallUnder 4oz"})
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path))
    assert out.status == "dryrun", (out.error, out.diff)
    assert "package 'Extra smallUnder 4oz' on the form, below the plan (Small)" in (out.note or ""), out.note
    assert "check the label when it sells" in out.note
    monkeypatch.setattr(ext_fake, "seen_for", lambda job: {**real(job), "package": ""})
    out, fake, _ = run(_with_fake([Outcome("dryrun")], mp="depop", selectors_path=selectors.path, dry=True,
                                  tmp=tmp_path))
    assert out.status == "failed" and "package" in out.diff, (out.error, out.diff)


def test_the_page_s_note_event_lands_in_the_row_s_note(tmp_path, selectors, monkeypatch):
    """2026-10-22: the page's `note` event (the package at the click, below the plan) is a line of the row's note —
    once — and a routine package note stays out of the owner's "check:" line."""
    from thrift_agent import crosslist
    from thrift_agent.post import ext_driver
    p = ext_driver.ExtensionPoster.__new__(ext_driver.ExtensionPoster)
    p.notes, p.lines = [], []
    p._say = lambda text: p.lines.append(text)
    text = "package 'Medium' at the click, below the plan (Large) — Depop's own choice; check the label when it sells"
    p._listen({"event": "note", "text": text})
    p._listen({"event": "note", "text": text})
    p._listen({"event": "note", "text": "  "})
    assert p.notes == [text] and p.lines == [text]
    assert crosslist.noteworthy("; ".join(["package: Depop's 'Medium' kept (ours would be Small)",
                                            "Depop's package size 'Small' before ours is below ours: Large chosen",
                                            "Depop changed the package size to 'Medium' (below Large): set back",
                                            text])) == text
    assert ext_driver.package_rank("MediumUnder 1lb") == 2 and ext_driver.package_rank("Extra large") == 4
    assert ext_driver.package_rank("extra small (up to 4 oz)") == 0 and ext_driver.package_rank("") == -1
    shown = ext_driver.PackageShown(["Small", "Medium"])
    assert shown.floor == "Medium" and shown.matches("Extra small") and not shown.matches("Huge")
    assert shown.below("Small") and not shown.below("Medium") and not shown.below("Large") and not shown.below("")


# ---------------------------------------------------------------- WO56b: the reload race (live 2026-11-09 10:32 PM)

def test_a_job_lost_with_a_reloaded_copy_of_the_extension_is_handed_again_to_the_copy_that_comes_back():
    """Live 2026-11-09 10:32 PM: the Thrift Chrome, started for two form checks right after a deploy, reloaded itself for
    the new files a moment after both jobs were handed; the reloaded copy knew nothing of them and each waited out its
    3 minutes ("the form wasn't done in 3 min"). Now its hello names the jobs it holds: one it doesn't hold, never
    spoken of, is handed to it again — and the event says so."""
    async def go():
        b = await _bridge()
        seen = []
        b.on_ext_event = seen.append
        try:
            r, w, _ = await ws_open(b.port)
            ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash(), "holding": []})
            assert (await ws_recv(r))["type"] == "welcome"
            job = b.submit("depop", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
            got = await ws_recv(r, timeout=2)
            assert got["type"] == "job" and job.handed is not None
            w.close()                                                  # the copy reloads: gone without a word
            for _ in range(100):
                if not b.sockets:
                    break
                await asyncio.sleep(0.02)
            r2, w2, _ = await ws_open(b.port)
            ws_send(w2, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash(), "holding": []})
            assert (await ws_recv(r2))["type"] == "welcome"
            again = await ws_recv(r2, timeout=2)
            w2.close()
            return job, got, again, seen
        finally:
            await b.close()
    job, got, again, seen = run(go())
    assert again["type"] == "job" and again["job"]["job_id"] == job.id == got["job"]["job_id"]
    assert {"event": "rehanded", "site": "depop", "mode": "dry_run", "job": job.id} in seen
    assert bm.ext_event_row(seen[-1]) == ("ext_job_rehanded", {"site": "depop", "mode": "dry_run", "job": job.id})


def test_never_handed_again_a_job_the_copy_holds_one_it_spoke_of_or_its_go_ahead_and_an_old_copy_changes_nothing():
    """The net is narrow: a job the new copy names (a worker woken from sleep keeps its jobs), one any copy already said
    a word about (its tab may be open), one whose go-ahead was sent (it may be live), and every job when the hello is
    an old copy's (no `holding`) — none is handed again."""
    async def go():
        b = await _bridge()
        try:
            held = b.submit("depop", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
            spoke = b.submit("vinted", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
            for job in (held, spoke):
                b.queue.remove(job)
                job.handed = 1.0
            b._event({"event": "progress", "job_id": spoke.id, "what": "tab opened"})
            assert b._rehand({held.id}) == 0                           # held there / spoken of: left alone
            clicked = b.submit("vinted", "publish", {"fields": {}, "copy": {}, "price": 1, "photos": []})
            b.queue.remove(clicked)
            clicked.handed, clicked.clicked = 1.0, True
            assert b._rehand(set()) == 1 and held.handed is None       # only `held`, once its copy forgot it
            r, w, _ = await ws_open(b.port)                            # an old copy: no `holding` in its hello
            lost = b.submit("depop", "verify", {"listing_url": "u"})
            b.queue.remove(lost)
            lost.handed = 1.0
            ws_send(w, {"type": "hello", "token": TOKEN, "loaded": bm.files_hash()})
            assert (await ws_recv(r))["type"] == "welcome"
            await asyncio.sleep(0.2)
            w.close()
            return held, spoke, clicked, lost
        finally:
            await b.close()
    _, spoke, clicked, lost = run(go())
    assert spoke.handed == 1.0 and clicked.handed == 1.0 and lost.handed == 1.0


def test_the_alarms_poll_hands_a_job_only_to_a_copy_that_loaded_our_files_and_tells_it_our_hash():
    """WO56b: GET /jobs/next (the way in while the socket is down) from a copy about to reload — its files older than
    ours — or one too old to say what it loaded gets no job (it would die with the reload); the answer carries our
    hash (X-Thrift-Hash) so the copy reloads at once."""
    async def go():
        b = await _bridge()
        job = b.submit("vinted", "dry_run", {"fields": {}, "copy": {}, "price": 1, "photos": []})
        h = {"X-Thrift-Token": TOKEN}
        async with _client(b) as c:
            old = await c.get("/jobs/next", headers=h)
            stale = await c.get("/jobs/next", headers={**h, "X-Thrift-Loaded": "the-files-before-the-deploy"})
            ours = await c.get("/jobs/next", headers={**h, "X-Thrift-Loaded": bm.files_hash()})
        await b.close()
        return job, old, stale, ours
    job, old, stale, ours = run(go())
    assert old.status_code == stale.status_code == 204
    assert old.headers["X-Thrift-Hash"] == stale.headers["X-Thrift-Hash"] == bm.files_hash()
    assert ours.status_code == 200 and ours.json()["job_id"] == job.id
