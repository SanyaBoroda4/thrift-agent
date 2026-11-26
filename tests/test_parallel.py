"""WO33 A1–A3: the three site workers (thrift_agent/post/parallel.py) — Poshmark in its own thread, Depop and Vinted
beside the bridge — with stub posters (no browser, no network): an item takes about its slowest site, not the sum; one
site failing or turned away never stops the others; one group line per item, links in order; "All done" only at the
end; and the publish rules unchanged with the workers concurrent (one click, 'posting' at the go-ahead)."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from ext_fake import FakeExtension

from thrift_agent import crosslist as crosslist_module
from thrift_agent import crosslist, notify
from thrift_agent.db import DB
from thrift_agent.post import parallel, runner
from thrift_agent.post.base import AccountBlocked, Outcome

from test_crosslist_flow import TITLE, ExtStub, _item, _settings, fields_for


class Meeting:
    """Each site's first listing waits (≤ 10 s) until every site has begun its own: they meet only when the sites run
    side by side — a proof of "at once" that no slow runner's clock can fake (WO33: a 0.5 s start spread failed on a
    loaded Windows CI runner)."""

    def __init__(self, sites=3, timeout=10.0):
        self.sites, self.timeout, self.started, self.met = sites, timeout, set(), {}

    async def arrive(self, site):
        self.started.add(site)
        end = time.monotonic() + self.timeout
        while len(self.started) < self.sites and time.monotonic() < end:
            await asyncio.sleep(0.01)
        self.met[site] = len(self.started) >= self.sites


class Timed:
    """A poster that takes `delay` seconds per listing and posts (or raises `fail` for the items in `fail_for`)."""

    def __init__(self, name, delay, driver="stub", fail=None, fail_for=(), meet=None):
        self.name, self.delay, self.driver = name, delay, driver
        self.fail, self.fail_for, self.meet = fail, set(fail_for), meet
        self.calls, self.fields, self.confirm, self.strict = [], None, None, False
        self.on_go_ahead = self.progress = None
        self.lines = []

    async def post(self, ctx, r, mode, dry_run, shots, stage="form"):
        self.calls.append((r.sku, time.monotonic()))
        if self.meet is not None and len(self.calls) == 1:
            await self.meet.arrive(self.name)
        await asyncio.sleep(self.delay)
        if self.fail is not None and r.sku in self.fail_for:
            raise self.fail
        url = {"poshmark": f"https://poshmark.com/listing/{r.sku}", "depop": f"https://www.depop.com/products/shop-{r.sku}/",
               "vinted": f"https://www.vinted.com/items/{abs(hash(r.sku)) % 10**8}"}[self.name]
        return Outcome("posted", url=url, clicked=True)

    async def find_live(self, ctx, r, since, created=None):
        return None, {}

    def listing_address(self, url):
        return url


class Ctx:
    async def close(self):
        pass


class PW:
    async def stop(self):
        pass


async def fake_open(profile, tz):
    return PW(), Ctx()


@pytest.fixture
def quick(monkeypatch):
    """The workers' pauses near zero; the group, the ops chat and the item views stubbed."""
    said = SimpleNamespace(group=[], ops=[])
    monkeypatch.setattr(parallel, "IDLE", 0.05)
    monkeypatch.setattr(parallel, "HOUSEKEEPING", 0.05)
    monkeypatch.setattr(parallel, "next_gap", lambda schedule: 0.0)
    monkeypatch.setattr(parallel.crosslist, "listing_gap", lambda s, mp: 0.0)   # Depop / Vinted: 30–90 s live
    monkeypatch.setattr(runner, "start_thrift_chrome", lambda s: "not in a test")
    monkeypatch.setattr(runner, "map_fields", lambda mp, view: fields_for(mp))
    monkeypatch.setattr(runner.ItemView, "from_row", classmethod(lambda cls, it: SimpleNamespace(
        render=SimpleNamespace(title=TITLE))))
    monkeypatch.setattr(notify, "group", lambda text: said.group.append(text))
    monkeypatch.setattr(notify, "group_photo", lambda path, caption: said.group.append(caption))
    monkeypatch.setattr(notify, "say", lambda text: said.ops.append(text))
    monkeypatch.setattr(notify, "photo", lambda path, caption, **k: said.ops.append(caption))
    monkeypatch.setattr(notify, "ops_photo", lambda path, caption, **k: said.ops.append(caption))
    monkeypatch.setattr(notify, "ops", lambda text, **k: said.ops.append(text) or True)   # WO69: buttons
    monkeypatch.setattr(runner, "_paused", lambda db: None)
    return said


LISTING_GAP = crosslist_module.listing_gap       # the real one (the quick fixture zeroes it)


def _run(s, db, ps):
    t0 = time.monotonic()
    asyncio.run(parallel.run_parallel(s, db, ps, dry=False, stage="form", opener=fake_open, until_idle=True))
    return time.monotonic() - t0


def test_an_item_takes_its_slowest_site_not_the_sum(tmp_path, quick):
    """3 items × 3 sites: Poshmark 1.2 s, Depop 0.8 s, Vinted 0.4 s a listing — one after the other that is 7.2 s; the
    workers side by side take about Poshmark's 3.6 s. (WO33: the times doubled and the bound set between the two, so a
    loaded CI runner's overhead — 1.6 s seen on Windows — can't cross it.)"""
    # The machine's own overhead first (workers starting, the idle turns before the end): the same run with listings
    # that take no time — a slow CI runner pays it in both runs.
    (tmp_path / "base").mkdir()
    s0 = _settings(tmp_path / "base", parallel=True)
    db0 = DB(s0.path("db"))
    for n in (1, 2, 3):
        _item(db0, n)
    base = _run(s0, db0, {"poshmark": Timed("poshmark", 0.0), "depop": Timed("depop", 0.0),
                          "vinted": Timed("vinted", 0.0)})
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    items = [_item(db, n) for n in (1, 2, 3)]
    meet = Meeting()
    ps = {"poshmark": Timed("poshmark", 1.2, meet=meet), "depop": Timed("depop", 0.8, meet=meet),
          "vinted": Timed("vinted", 0.4, meet=meet)}
    took = _run(s, db, ps)
    assert all(db.listing(i, mp)["status"] == "posted" for i in items for mp in ps), [
        dict(r) for r in db.conn.execute("SELECT item_id, marketplace, status, error FROM listings")]
    assert meet.met == {"poshmark": True, "depop": True, "vinted": True}   # one item, three sites at once
    assert took - base < 6.0, (took, base)                         # about Poshmark's 3.6 s, not the 7.2 s sum


def test_no_pause_between_listings_on_any_site(tmp_path, quick, monkeypatch):
    """WO37 (the owner's decision): no pause after a listing on any site — schedule.gap_seconds and each site's
    marketplaces.<m>.gap_seconds are [0, 0] and there is no occasional longer break; the hourly cap no longer makes a
    site wait out the hour. Each worker still asks for its own gap (Poshmark the schedule's, the others their own)."""
    import yaml
    from thrift_agent.config import ROOT
    from thrift_agent.scheduler import next_gap
    base = yaml.safe_load((ROOT / "config" / "settings.yaml").read_text(encoding="utf-8"))
    s = _settings(tmp_path, parallel=True)
    s.data["schedule"]["gap_seconds"] = base["schedule"]["gap_seconds"]          # the repo's own settings
    for mp in ("depop", "vinted"):
        s.data["marketplaces"][mp]["gap_seconds"] = base["marketplaces"][mp]["gap_seconds"]
    assert {LISTING_GAP(s, mp) for mp in ("poshmark", "depop", "vinted") for _ in range(50)} == {0.0}
    assert {next_gap(s["schedule"]) for _ in range(200)} == {0.0}           # not even the one-in-ten longer break
    assert base["marketplaces"]["depop"]["gap_seconds"] == [0, 0] == base["marketplaces"]["vinted"]["gap_seconds"]
    assert base["schedule"]["gap_seconds"] == [0, 0] and base["schedule"]["per_hour_max"] >= 60
    assert base["schedule"]["daily_cap"] == 25                              # kept: the owner decides
    asked = []
    monkeypatch.setattr(parallel, "next_gap", lambda schedule: asked.append(("poshmark", schedule["gap_seconds"])) or 0.0)
    monkeypatch.setattr(parallel.crosslist, "listing_gap", lambda s_, mp: asked.append((mp, None)) or 0.0)
    db = DB(s.path("db"))
    _item(db, 1)
    ps = {"poshmark": Timed("poshmark", 0.05), "depop": Timed("depop", 0.05), "vinted": Timed("vinted", 0.05)}
    _run(s, db, ps)
    assert ("poshmark", [0, 0]) in asked and ("depop", None) in asked and ("vinted", None) in asked
    assert not any(mp in ("depop", "vinted") and gap is not None for mp, gap in asked)   # never the schedule's for them


def test_one_line_per_item_in_order_and_all_done_last(tmp_path, quick):
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    items = [_item(db, n) for n in (1, 2)]
    ps = {"poshmark": Timed("poshmark", 0.2), "depop": Timed("depop", 0.1), "vinted": Timed("vinted", 0.3)}
    _run(s, db, ps)
    # WO34: one card per item, each as it ends (on the dev machine an edit prints again: the card the 💤 line moved off
    # — whether it moves depends on the workers' timing; the Mac's own test run saw three prints for two items)
    cards = {i: [k for k, g in enumerate(quick.group) if g.startswith("✅") and f"/listing/{i}" in g] for i in items}
    assert all(cards[i] for i in items)
    assert cards[items[0]][0] < cards[items[1]][0]                        # in order
    final = {i: quick.group[cards[i][-1]] for i in items}
    for line in final.values():
        assert line.index("Poshmark</a>") < line.index("Depop</a>") < line.index("Vinted</a>")
    newest = max(items, key=lambda i: cards[i][0])
    assert "All done" in final[newest] and all("All done" not in final[i] for i in items if i != newest)


def test_one_site_turned_away_never_stops_the_others(tmp_path, quick):
    """Depop shows a login page on the first item: Depop alone stops for the window (its one plain line); Poshmark and
    Vinted list every item, and each item's line names the sites that took it."""
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    items = [_item(db, n) for n in (1, 2, 3)]
    ps = {"poshmark": Timed("poshmark", 0.1),
          "depop": Timed("depop", 0.1, fail=AccountBlocked("Depop: not logged in", page="login"), fail_for=items),
          "vinted": Timed("vinted", 0.1)}
    _run(s, db, ps)
    assert all(db.listing(i, "poshmark")["status"] == "posted" for i in items)
    assert all(db.listing(i, "vinted")["status"] == "posted" for i in items)
    assert crosslist.blocked(db, "depop") and len(ps["depop"].calls) == 1
    # WO56: a sign-in is a human step — ONE private message ("reply show"), never the group's line
    assert sum(m.startswith("🔐 Depop wants you to sign in") for m in quick.ops) == 1
    assert not any("needs you to log in" in g for g in quick.group)
    # each item's card, as it ends: on the dev machine an edit prints again (WO34: the card that carried the 💤 line is
    # edited without it when a later card takes it — whether that happens depends on the workers' timing)
    cards = {i: [g for g in quick.group if g.startswith("✅") and f"/listing/{i}" in g] for i in items}
    assert all(cards[i] for i in items)
    assert all("Depop</a>" not in c[-1] and "⏳ Depop — next try " in c[-1] and "Vinted</a>" in c[-1]
               for c in cards.values())                                   # WO53: when and why, plainly


def test_a_poshmark_failure_stops_poshmark_alone(tmp_path, quick):
    """A login wall on Poshmark (its own worker, its own thread): Poshmark stops for the window — never the owner's
    PAUSE for all — and Depop and Vinted go on with every item."""
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    items = [_item(db, n) for n in (1, 2)]
    ps = {"poshmark": Timed("poshmark", 0.1, fail=AccountBlocked("Poshmark: logged out", page="login"),
                            fail_for=items),
          "depop": Timed("depop", 0.1), "vinted": Timed("vinted", 0.1)}
    _run(s, db, ps)
    assert not s.flag_set("PAUSE") and crosslist.blocked(db, "poshmark")
    assert all(db.listing(i, mp)["status"] == "posted" for i in items for mp in ("depop", "vinted"))
    assert db.listing(items[0], "poshmark")["status"] == "queued"     # put back: nothing reached Poshmark
    assert db.listing(items[1], "poshmark") is None                    # stopped for the window: never taken
    assert sum(m.startswith("🔐 Poshmark wants you to sign in") for m in quick.ops) == 1     # WO56: privately, once
    assert not any("needs you to log in" in g for g in quick.group)


def test_the_extension_sites_run_side_by_side_one_click_each_posting_at_the_go_ahead(tmp_path, quick,
                                                                                         verified_selectors):
    """The real driver and bridge, the stand-in extension answering Depop and Vinted at the same time: each listing
    clicked exactly once, and no row 'posting' before its go-ahead (WO32b's rule, with the workers concurrent)."""
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    items = [_item(db, n) for n in (1, 2)]
    seen_states = []
    real_claim = db.claim_listing

    def claim(iid, mp, count=True):                                   # the go-ahead: what the row was just before
        seen_states.append((mp, db.listing(iid, mp)["status"]))
        return real_claim(iid, mp, count)
    db.claim_listing = claim
    stubs = {mp: SimpleNamespace(name=mp, calls=[], results=[Outcome("posted", url=(
        "https://www.depop.com/products/shop-{slug}/" if mp == "depop" else "https://www.vinted.com/items/{iid}"),
        clicked=True)]) for mp in ("depop", "vinted")}
    ps = {"poshmark": Timed("poshmark", 0.1), **{mp: ExtStub(stubs[mp], verified_selectors) for mp in stubs}}
    _run(s, db, ps)
    fake: FakeExtension = ps["depop"].fake
    assert sorted(fake.clicked) == sorted((mp, i) for i in items for mp in ("depop", "vinted"))   # once each
    assert all(db.listing(i, mp)["status"] == "posted" for i in items for mp in ("depop", "vinted"))
    assert sorted(seen_states) == sorted((mp, "queued") for _ in items for mp in ("depop", "vinted"))


@pytest.fixture
def verified_selectors(tmp_path):
    import json

    from thrift_agent.bridge import EXT_DIR
    data = json.loads((EXT_DIR / "selectors.json").read_text(encoding="utf-8"))
    for site in ("vinted", "depop"):
        for step in data[site]["steps"].values():
            step["verified"] = True
    path = tmp_path / "selectors-verified.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_the_cross_rows_are_queued_at_approval_not_after_poshmark(tmp_path, quick):
    s = _settings(tmp_path, parallel=True)
    db = DB(s.path("db"))
    iid = _item(db)
    assert parallel.feed(s, db) == [iid]
    assert db.listing(iid, "depop")["status"] == "queued" and db.listing(iid, "vinted")["status"] == "queued"
    assert parallel.feed(s, db) == []                                  # once


def test_parallel_is_the_default_and_the_switch_falls_back(tmp_path):
    s = _settings(tmp_path, parallel=True)
    ext = {"poshmark": Timed("poshmark", 0), "depop": Timed("depop", 0, driver="extension")}
    assert parallel.parallel_ok(s, ext, once=False)
    assert not parallel.parallel_ok(s, ext, once=True)
    assert not parallel.parallel_ok(_settings(tmp_path, parallel=False), ext, once=False)
    playwright_cross = {"poshmark": Timed("poshmark", 0), "depop": Timed("depop", 0, driver="playwright")}
    assert not parallel.parallel_ok(s, playwright_cross, once=False)  # it would need Poshmark's Chrome profile


def test_the_crosslist_dry_run_fills_the_extension_sites_together(tmp_path, monkeypatch, capsys):
    """WO33: `thrift crosslist --dry-run <item>` (the poster stopped) fills Depop and Vinted at the same time, each in
    its own window — about the slower site's time; `--one-by-one` the old way, the sum. Each time is printed."""
    from thrift_agent import cli
    from thrift_agent.post import runner as runner_mod

    async def fake_cross(s, db, ps, ctx, iid, mp, dry, request, progress):
        progress("form open")
        await asyncio.sleep(0.4)
        return SimpleNamespace(status="dryrun", error=None, screenshot=None)

    async def nothing(*a, **k):
        return None

    async def no_bridge(*a, **k):
        return None, None
    monkeypatch.setattr(runner_mod, "posters", lambda s: {"depop": SimpleNamespace(driver="extension"),
                                                         "vinted": SimpleNamespace(driver="extension")})
    monkeypatch.setattr(runner_mod, "open_bridge", no_bridge)
    monkeypatch.setattr(runner_mod, "connect_extension", nothing)
    monkeypatch.setattr(runner_mod, "close_bridge", nothing)
    monkeypatch.setattr(runner_mod, "uses_browser", lambda ps: False)
    monkeypatch.setattr(runner_mod, "run_cross", fake_cross)
    s = _settings(tmp_path)
    timings = {}
    for together in (True, False):
        t0 = time.monotonic()
        asyncio.run(cli._crosslist_dry_run(s, None, "i_x", ["depop", "vinted"], together=together))
        timings[together] = time.monotonic() - t0
    out = capsys.readouterr().out
    # (0.75: Windows' clock ticks in ~16 ms steps — two 0.4 s sleeps have measured 0.797 s)
    assert timings[False] >= 0.75 and timings[True] < timings[False] - 0.25, timings   # the slower site, not the sum
    assert "depop: form open" in out and "together" in out and "one after another" in out


# -------------------------------------------------------- 2026-10-20: the first listing after a wake waits for the network

def test_the_first_listing_after_a_wake_waits_for_the_network(monkeypatch, tmp_path):
    """Live 2026-10-20 (the leggings on Depop): the job began 20 s after the Mac woke, the network still coming up (the
    worker's own Telegram poll failed with a DNS error at the same moment) — 0 of 2 photos showed in 110 s."""
    import asyncio as _asyncio

    from thrift_agent.db import DB as _DB
    from thrift_agent.post import parallel as _parallel
    db = _DB(tmp_path / "state.db")
    slept = []

    async def fake_sleep(sec):
        slept.append(sec)
    monkeypatch.setattr(_parallel.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(_parallel.power, "last_wake", lambda: 1000.0)
    assert _asyncio.run(_parallel.settle_after_wake(db, "depop", now=1020.0)) == 25.0 and slept == [25.0]
    assert _asyncio.run(_parallel.settle_after_wake(db, "depop", now=1100.0)) == 0.0 and slept == [25.0]
    assert _asyncio.run(_parallel.settle_after_wake(db, "depop", now=900.0)) == 0.0          # a clock set back: no wait
    monkeypatch.setattr(_parallel.power, "last_wake", lambda: None)
    assert _asyncio.run(_parallel.settle_after_wake(db, "vinted", now=1020.0)) == 0.0
    assert [r[0] for r in db.conn.execute("SELECT kind FROM events")].count("awake_grace") == 1
