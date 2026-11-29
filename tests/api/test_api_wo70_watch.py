"""WO70 §3: a silent stall must be impossible. Live 2026-11-26: 9 items shared and nothing posted for hours — the
poster stopped 3 h 20 min after a failed deploy, memory pressure held every new listing, the price cards waited behind
an unanswered photo sheet, the Thrift Chrome's extension was missing — and nobody was told. thrift-api is the watchdog:
each rule is ONE private line per incident; it rests while the Mac is quiet on purpose or starting back (8:30 AM –
2:00 PM, + 30 min) and counts only its working time; what the heartbeat doesn't say is unknown, never an alarm.

Thu 2026-11-26 is EST (UTC−5); the quiet hours are the owner's (on: the Mac's heartbeat carries them)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from apitools import texts

from thrift_api import core, stalls, timers, watch
from thrift_api.util import iso

UTC = timezone.utc
NY = ZoneInfo("America/New_York")
THU = date(2026, 11, 26)
MAC_QUIET = {"enabled": True, "start": "08:30", "end": "14:00", "timezone": "America/New_York", "days": "all",
             "allow_takedowns": False, "override": None}
TAIL = " Is it plugged in, with the lid open? Her photos are safe in the cloud and will go up when it's back."


def ny(h: int, m: int = 0, day: date = THU) -> datetime:
    return datetime.combine(day, time(h, m), tzinfo=NY).astimezone(UTC)


def beat(db, at: datetime, **parts) -> None:
    """The Mac's heartbeat at `at`, its quiet hours and the WO70 parts given."""
    core.heartbeat(db, "mac", {"quiet": MAC_QUIET, **parts}, at)


def poster(running, at: datetime | None = None) -> dict:
    return {"worker": True, "poster": {"running": running, "beat": iso(at) if at else None}}


@pytest.fixture
def live(db, monkeypatch):
    monkeypatch.setenv("SALES_MODE", "live")
    core.put_setting(db, "go_live_at", "2026-10-01T00:00:00+00:00")


def upload(db, sid: str, last: datetime, n: int = 6, fetched: datetime | None = None, test: int = 0) -> None:
    """A share the iPhone uploaded to Azure (shares_in), its last photo at `last`."""
    db.execute("INSERT INTO shares_in (share_id, count, received, started_at, ended_at, last_received_at, fetched_at, "
               "test) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
               (sid, n, n, iso(last - timedelta(minutes=1)), iso(last), iso(last), iso(fetched) if fetched else None,
                test))


def ledger(db, sid: str, at: datetime, **fields) -> None:
    """The Mac's share ledger row, as /sync mirrors it."""
    core.sync(db, {"items": [], "listings": [], "shares": [{"id": sid, "source": "azure", "expected": 6, "received": 6,
                                                            "received_at": iso(at), "updated_at": iso(at), **fields}]},
              at)


def item(db, iid: str, priced: datetime, title: str = "Zara Moto Jacket", test: int = 0, status: str = "ready",
         **rows) -> None:
    """An item priced at `priced`; `rows`: its listings as {site: status or (status, error) or (status, error,
    posted_at)}."""
    listings = []
    for mp, row in rows.items():
        status_, error, posted = (row, None, None) if isinstance(row, str) else (tuple(row) + (None, None))[:3]
        listings.append({"item_id": iid, "marketplace": mp, "status": status_, "error": error,
                         "posted_at": iso(posted) if posted else None, "updated_at": iso(priced)})
    core.sync(db, {"items": [{"id": iid, "title": title, "price": 80, "status": status, "priced": True, "test": test,
                              "priced_at": iso(priced), "created_at": iso(priced), "updated_at": iso(priced)}],
                   "listings": listings}, priced)


# --- 🛑 the agent not running (timers.mac_watch: one rule for one outage) -------------------------------------------

def test_the_poster_stopped_after_a_failed_deploy_is_one_line_with_its_why_and_one_back(db, live, sent):
    beat(db, ny(15, 0), services=poster(False, ny(14, 50)),
         deploy={"commit": "355c87f", "rc": 1, "at": iso(ny(14, 52)), "rolled_back_to": "18c9772"})
    assert timers.mac_watch(db, ny(15, 1), "live") == "offline"
    assert sent == [("ops", "🛑 The agent isn't running on the Mac since 2:50 PM (today's update failed). The previous "
                            "version is back, but nothing is posted until the poster runs again.", False)]
    for h, m in ((15, 6), (15, 11)):
        assert timers.mac_watch(db, ny(h, m), "live") == "offline"           # once per outage
    beat(db, ny(15, 15), services=poster(True, ny(15, 15)))
    assert timers.mac_watch(db, ny(15, 16), "live") == "back"
    assert texts(sent) == [sent[0][1], "✅ The agent is running again on the Mac."]
    assert timers.mac_watch(db, ny(15, 21), "live") == "ok" and len(sent) == 2


def test_the_poster_down_is_proven_by_the_macs_own_heartbeat_never_by_an_old_picture(db, live, sent):
    """A deploy stops the poster and starts it a few minutes later: the heartbeat in between says "not running" —
    judged at that heartbeat (3 minutes), never at the API's clock, so the restart is no outage."""
    beat(db, ny(15, 0), services=poster(False, ny(14, 57)))
    for h, m in ((15, 5), (15, 12), (15, 19)):                                # the picture ages, the proof doesn't
        assert timers.mac_watch(db, ny(h, m), "live") == "poster_off", (h, m)
    beat(db, ny(15, 15), services=poster(True, ny(15, 15)))
    assert timers.mac_watch(db, ny(15, 20), "live") == "ok"
    # a Mac that doesn't give the poster's beat: the first heartbeat that said "not running", then one 10 min later
    beat(db, ny(15, 30), services={"poster": {"running": False}})
    assert timers.mac_watch(db, ny(15, 31), "live") == "poster_off"
    beat(db, ny(15, 45), services={"poster": {"running": False}})
    assert timers.mac_watch(db, ny(15, 46), "live") == "offline"
    assert texts(sent) == ["🛑 The agent isn't running on the Mac since 3:30 PM (its poster stopped). Nothing is posted "
                           "until it runs again."]


def test_the_poster_down_is_told_at_any_hour_silently_at_night(db, live, sent):
    beat(db, ny(23, 30), services=poster(False, ny(23, 0)))
    assert timers.mac_watch(db, ny(23, 35), "live") == "offline"
    assert sent[-1][1].startswith("🛑 The agent isn't running on the Mac since 11:00 PM (its poster stopped).")
    assert sent[-1][2] is True                                                # 10 PM – 7 AM: silent


def test_one_outage_is_one_line_whichever_way_it_goes(db, live, sent):
    beat(db, ny(16, 0), services=poster(False, ny(15, 40)))
    assert timers.mac_watch(db, ny(16, 1), "live") == "offline"               # the poster down: said
    assert timers.mac_watch(db, ny(16, 40), "live") == "offline"              # … then the Mac silent: the same outage
    beat(db, ny(17, 0), services=poster(False, ny(15, 40)))                   # back, its poster still down
    assert timers.mac_watch(db, ny(17, 1), "live") == "offline"
    assert len(sent) == 1
    beat(db, ny(17, 10), services=poster(True, ny(17, 10)))
    assert timers.mac_watch(db, ny(17, 11), "live") == "back"
    assert texts(sent)[-1] == "✅ The agent is running again on the Mac."
    # silent first, back with the poster down: no "back" until it runs
    beat(db, ny(18, 0), services=poster(True, ny(18, 0)))
    assert timers.mac_watch(db, ny(18, 21), "live") == "offline"
    assert texts(sent)[-1] == "🛑 The agent isn't running on the Mac since 6:00 PM (asleep or off)." + TAIL
    beat(db, ny(18, 30), services=poster(False, ny(18, 0)))
    assert timers.mac_watch(db, ny(18, 31), "live") == "offline" and len(sent) == 3
    beat(db, ny(18, 45), services=poster(True, ny(18, 45)))
    assert timers.mac_watch(db, ny(18, 46), "live") == "back" and len(sent) == 4


def test_a_silent_mac_on_a_low_battery_may_have_run_flat(db, live, sent):
    beat(db, ny(16, 0), battery={"percent": 12, "ac": False})
    assert timers.mac_watch(db, ny(16, 20), "live") == "ok"                   # 20 minutes: the beat's slack
    assert timers.mac_watch(db, ny(16, 21), "live") == "offline"
    assert texts(sent) == ["🛑 The agent isn't running on the Mac since 4:00 PM (on battery, maybe ran flat). Plug it "
                           "in and open the lid — her photos are safe in the cloud and will go up when it's back."]


def test_a_failed_deploy_long_before_is_never_the_why(db, live, sent):
    beat(db, ny(18, 0), deploy={"rc": 1, "at": iso(ny(15, 0))})               # 3 h before the silence began
    assert timers.mac_watch(db, ny(18, 25), "live") == "offline"
    assert texts(sent) == ["🛑 The agent isn't running on the Mac since 6:00 PM (asleep or off)." + TAIL]


def test_the_poster_not_back_after_the_quiet_hours_is_told_once_they_settled(db, live, sent):
    beat(db, ny(8, 25), services=poster(False, ny(8, 0)))                     # proven down before the quiet hours …
    for h, m in ((8, 31), (11, 0), (14, 10)):                                 # … but quiet on purpose: never said
        assert timers.mac_watch(db, ny(h, m), "live") == "quiet", (h, m)
    beat(db, ny(14, 5), services=poster(False, ny(8, 28)))                    # the quiet job started the worker only
    assert timers.mac_watch(db, ny(14, 6), "live") == "quiet"                 # 2 + 5 working minutes, starting back
    assert core.setting(db, timers.MAC_DOWN) is None
    beat(db, ny(14, 20), services=poster(False, ny(8, 28)))
    assert timers.mac_watch(db, ny(14, 25), "live") == "quiet"                # proven, but starting back
    assert sent == []
    assert timers.mac_watch(db, ny(14, 31), "live") == "offline"
    assert texts(sent) == ["🛑 The agent isn't running on the Mac since 8:28 AM (its poster stopped). Nothing is posted "
                           "until it runs again."]


def test_a_heartbeat_that_doesnt_say_is_never_a_poster_alarm(db, live, sent):
    for services in (None, {}, {"worker": True}, {"poster": {"running": None}}, {"poster": "yes"}):
        beat(db, ny(16, 0), **({"services": services} if services is not None else {}))
        assert timers.mac_watch(db, ny(16, 10), "live") == "ok", services
    assert sent == []


def test_the_mac_line_runs_every_5_minutes_now(db, live, sent):
    out = timers.every_5_min(db, ny(16, 0))
    assert out["mac"] == "never" and set(out["stalls"]) == {"shares", "priced", "deploy", "blocked", "battery",
                                                            "orders"}                      # WO72: the orders unread
    assert "mac" not in timers.every_15_min(db, ny(16, 0))


# --- 📦 a share with no price card --------------------------------------------------------------------------------

SID = "2026-11-26_144100_ab12"


def test_a_share_behind_an_unanswered_photo_sheet_is_told_once_after_20_minutes(db, live, sent):
    """The live case: the price cards waited behind her open [Wrong photos] sheet — the old watchdog called "her"
    never stuck and waited 2 hours."""
    upload(db, SID, ny(14, 42), fetched=ny(14, 43))
    ledger(db, SID, ny(14, 43), complete_at=iso(ny(14, 44)), grouped_at=iso(ny(14, 47)), state="her",
           waiting="her reply to the photo sheet ([Wrong photos])", moved_at=iso(ny(14, 47)))
    beat(db, ny(15, 0), services=poster(True, ny(15, 0)))
    assert stalls.shares_uncarded(db, ny(15, 1), "live") == []                # 19 minutes after its last photo
    assert stalls.shares_uncarded(db, ny(15, 2), "live") == [SID]
    assert sent == [("ops", "📦 Photos shared at 2:41 PM haven't become price cards yet — stage: waiting for her reply "
                            "to the photo sheet ([Wrong photos]); the Mac is running.", False)]
    assert stalls.shares_uncarded(db, ny(15, 30), "live") == []               # once
    assert timers.every_5_min(db, ny(15, 10))["stalls"]["shares"] == [] and len(sent) == 1


def test_a_share_in_azure_while_the_mac_is_down_names_both(db, live, sent):
    beat(db, ny(17, 30), services=poster(True, ny(17, 30)))
    upload(db, "2026-11-26_174000_cd34", ny(17, 41))
    assert stalls.shares_uncarded(db, ny(18, 2), "live") == ["2026-11-26_174000_cd34"]
    assert texts(sent) == ["📦 Photos shared at 5:40 PM haven't become price cards yet — stage: still in Azure — the "
                           "Mac hasn't taken it; the Mac is not answering since 5:30 PM."]
    assert watch.uploads_watch(db, ny(18, 2), "live") == []                   # the older net needs the Mac online


def test_a_share_when_the_poster_is_stopped_and_one_that_failed(db, live, sent):
    beat(db, ny(16, 0), services=poster(False, ny(15, 0)))
    ledger(db, "2026-11-26_153000_ef56", ny(15, 31), complete_at=iso(ny(15, 32)), outcome="failed",
           reason="KeyError: 'photo_roles'")
    ledger(db, "2026-11-26_154000_aa11", ny(15, 41), complete_at=iso(ny(15, 42)), state="work",
           waiting="its items to be processed (1 of 4 done)", moved_at=iso(ny(15, 50)))
    assert stalls.shares_uncarded(db, ny(16, 2), "live") == ["2026-11-26_153000_ef56", "2026-11-26_154000_aa11"]
    assert texts(sent) == [
        "📦 Photos shared at 3:30 PM haven't become price cards yet — stage: it failed — KeyError: 'photo_roles'; the "
        "Mac is running, its poster stopped.",
        "📦 Photos shared at 3:40 PM haven't become price cards yet — stage: waiting for its items to be processed (1 of "
        "4 done); the Mac is running, its poster stopped."]


def test_shares_with_no_card_by_design_are_never_chased(db, live, sent):
    beat(db, ny(16, 0))
    at = ny(15, 0)
    for n, outcome in enumerate(("repeat", "empty", "same_share", "joined", "held", "replaced")):
        ledger(db, f"2026-11-26_15000{n}_x", at, complete_at=iso(at), outcome=outcome)
    ledger(db, "2026-11-26_150010_x", at, complete_at=iso(at), outcome="failed", reason="repeat share: same photos as …")
    ledger(db, "2026-11-26_150011_x", at, complete_at=iso(at), outcome="failed",
           reason="the share folder vanished before it was taken")
    ledger(db, "2026-11-26_150012_x", at, complete_at=iso(at), carded_at=iso(at), state="send", waiting="the next card")
    ledger(db, "2026-11-26_150013_x", at, complete_at=iso(at), state="done")
    ledger(db, "2026-11-26_150014_x", at, complete_at=iso(at), test=1)
    upload(db, "2026-11-26_150015_x", at, test=1)
    upload(db, "2026-11-26_150016_x", at, fetched=at + timedelta(minutes=1))     # taken, its ledger row not synced yet
    ledger(db, "2026-11-25_150000_old", ny(15, 0, date(2026, 11, 25)), complete_at=iso(ny(15, 0, date(2026, 11, 25))))
    assert stalls.shares_uncarded(db, ny(16, 0), "live") == [] and sent == []


def test_a_share_is_never_told_in_the_quiet_hours_and_counts_working_time(db, live, sent):
    upload(db, "2026-11-26_082000_qq11", ny(8, 21))
    beat(db, ny(8, 22))
    for h, m in ((8, 29), (10, 0), (14, 0), (14, 29)):
        assert stalls.shares_uncarded(db, ny(h, m), "live") == [], (h, m)
    beat(db, ny(14, 25), services=poster(True, ny(14, 25)))
    assert stalls.shares_uncarded(db, ny(14, 30), "live") == ["2026-11-26_082000_qq11"]   # 9 + 30 working minutes
    assert texts(sent)[-1].endswith("stage: still in Azure — the Mac hasn't taken it; the Mac is running.")


def test_a_share_the_older_watchdog_told_is_not_told_twice(db, live, sent):
    beat(db, ny(16, 0))
    upload(db, "2026-11-26_160000_dup1", ny(16, 1))
    for minutes in range(5, 45, 5):
        beat(db, ny(16, minutes))
        timers.every_5_min(db, ny(16, minutes))
    assert texts(sent) == ["⏳ Share 4:00 PM (6 photos) is in Azure but the Mac hasn't taken it (since 4:01 PM)"]


# --- ⏳ a price set, live nowhere ---------------------------------------------------------------------------------

def test_a_price_not_posted_anywhere_in_30_minutes_names_each_sites_hold(db, live, sent):
    beat(db, ny(15, 15), services=poster(True, ny(15, 15)),
         memory={"level": 2, "waiting": ["poshmark", "ebay"], "since": iso(ny(14, 43))},
         ext={"link": "missing", "installed": False},
         sites={"vinted": {"kind": "account", "page": "login", "owner": False, "since": iso(ny(1, 4)),
                           "reason": "logged out"}})
    item(db, "i_1", ny(14, 50), poshmark="queued", depop="queued", vinted="queued")
    assert stalls.priced_unposted(db, ny(15, 19), "live") == []
    assert stalls.priced_unposted(db, ny(15, 20), "live") == ["i_1"]
    assert sent == [("ops", "⏳ Zara Moto Jacket priced at 2:50 PM isn't posted yet — waiting on: Poshmark: waiting in "
                            "line — the Mac is low on memory since 2:43 PM; Depop: waiting in line — the Thrift "
                            "Chrome's extension is missing; Vinted: waiting in line — logged out since 1:04 AM, the "
                            "Thrift Chrome's extension is missing.", False)]
    assert stalls.priced_unposted(db, ny(15, 50), "live") == []               # once


def test_the_rows_own_reasons_a_silent_mac_and_ebay(db, live, sent):
    beat(db, ny(15, 0), ebay={"on": True})
    item(db, "i_2", ny(15, 5), "Edikted Crochet Mini Dress", poshmark=("failed", "PosterError: the cover dialog differs"),
         depop="posting", ebay="queued")
    assert stalls.priced_unposted(db, ny(15, 40), "live") == ["i_2"]
    assert texts(sent) == ["⏳ Edikted Crochet Mini Dress priced at 3:05 PM isn't posted yet — waiting on: Poshmark: "
                           "PosterError: the cover dialog differs; Depop: being posted now; Vinted: not queued yet; "
                           "eBay: waiting in line; the Mac: not answering since 3:00 PM."]


def test_an_item_live_somewhere_a_test_item_and_a_dropped_twin_are_never_chased(db, live, sent):
    beat(db, ny(16, 0))
    item(db, "i_live", ny(15, 0), poshmark=("posted", None, ny(15, 10)), depop="queued")
    item(db, "i_sold", ny(15, 0), depop=("sold", None, ny(15, 10)))
    item(db, "i_test", ny(15, 0), test=1, poshmark="queued")
    item(db, "i_twin", ny(15, 0), status="dropped", poshmark="skipped")
    item(db, "i_old", ny(15, 0) - timedelta(days=4), poshmark="queued")
    assert stalls.priced_unposted(db, ny(16, 0), "live") == [] and sent == []


def test_a_price_set_before_the_quiet_hours_waits_for_working_time(db, live, sent):
    beat(db, ny(8, 15))
    item(db, "i_q", ny(8, 20), poshmark="queued")
    for h, m in ((8, 50), (12, 0), (14, 29)):
        assert stalls.priced_unposted(db, ny(h, m), "live") == [], (h, m)
    beat(db, ny(14, 25))
    assert stalls.priced_unposted(db, ny(14, 30), "live") == ["i_q"]          # 10 + 30 working minutes


def test_a_heartbeat_without_the_new_parts_names_only_the_rows(db, live, sent):
    beat(db, ny(16, 0), memory={"level": 1}, ext={"link": "missing", "installed": None})
    item(db, "i_3", ny(15, 20), poshmark="queued", depop="queued", vinted="queued")
    assert stalls.priced_unposted(db, ny(16, 0), "live") == ["i_3"]
    assert texts(sent) == ["⏳ Zara Moto Jacket priced at 3:20 PM isn't posted yet — waiting on: Poshmark: waiting in "
                           "line; Depop: waiting in line; Vinted: waiting in line."]


# --- ⚠️ a failed deploy -------------------------------------------------------------------------------------------

def test_a_failed_deploy_is_said_once_per_deploy(db, live, sent):
    beat(db, ny(15, 6), services=poster(False, ny(15, 0)), deploy={"commit": "355c87f", "rc": 1, "at": iso(ny(15, 5)),
                                                                   "rolled_back_to": "18c9772"})
    assert stalls.deploy_failed(db, ny(15, 7), "live") == [iso(ny(15, 5))]
    assert sent == [("ops", "⚠️ Today's update didn't go in — the previous version is running again — but the poster "
                            "isn't running.", False)]
    assert stalls.deploy_failed(db, ny(15, 12), "live") == []                 # once per deploy
    beat(db, ny(16, 1), services=poster(True, ny(16, 1)), deploy={"rc": "2", "at": iso(ny(16, 0))})
    assert stalls.deploy_failed(db, ny(16, 2), "live") == [iso(ny(16, 0))]
    assert texts(sent)[-1] == "⚠️ Today's update didn't go in — the previous version is running again."


@pytest.mark.parametrize("deploy", [None, {}, {"rc": 0, "at": "2026-11-26T20:44:03+00:00"}, {"rc": None, "at":
                                    "2026-11-26T20:44:03+00:00"}, {"rc": 1}, {"rc": 1, "at": "soon"}, {"rc": True,
                                    "at": "2026-11-26T20:44:03+00:00"}, {"rc": 1, "at": "2026-11-25T14:00:00+00:00"},
                                    "failed"])
def test_a_deploy_that_succeeded_or_doesnt_say_is_never_said(db, live, sent, deploy):
    beat(db, ny(15, 50), **({"deploy": deploy} if deploy is not None else {}))
    assert stalls.deploy_failed(db, ny(16, 0), "live") == [] and sent == []


def test_a_failed_deploy_waits_for_the_quiet_hours_to_settle(db, live, sent):
    beat(db, ny(8, 26), deploy={"rc": 1, "at": iso(ny(8, 25))})
    for h, m in ((8, 40), (13, 0), (14, 20)):
        assert stalls.deploy_failed(db, ny(h, m), "live") == [], (h, m)
    assert stalls.deploy_failed(db, ny(14, 31), "live") == [iso(ny(8, 25))]


# --- ⛔ a site blocked for hours ----------------------------------------------------------------------------------

def test_a_site_blocked_two_hours_is_said_once_per_pause_with_what_it_holds(db, live, sent):
    login = {"kind": "account", "page": "login", "owner": False, "since": iso(ny(14, 40)), "reason": "logged out"}
    item(db, "i_a", ny(15, 0), depop="queued")
    item(db, "i_b", ny(15, 5), depop="posting")
    item(db, "i_t", ny(15, 5), test=1, depop="queued")
    db.execute("INSERT INTO delist_tasks (id, sale_id, item_id, marketplace, status, attempts, created_at, kind) "
               "VALUES ('t_1', 's_1', 'i_x', 'depop', 'pending', 0, ?, 'delist')", (iso(ny(16, 0)),))
    beat(db, ny(16, 35), sites={"depop": login})
    assert stalls.sites_blocked(db, ny(16, 39), "live") == []
    assert stalls.sites_blocked(db, ny(16, 40), "live") == ["depop|" + iso(ny(14, 40))]
    assert sent == [("ops", "⛔ Depop has been blocked since 2:40 PM (logged out) — holding 2 items waiting to post and "
                            "1 take-down.", False)]
    beat(db, ny(16, 50), sites={"depop": login})
    assert stalls.sites_blocked(db, ny(16, 55), "live") == []                 # once per pause
    failed = {"kind": "site", "page": None, "owner": False, "since": iso(ny(17, 0)),
              "reason": "its sell form changed (shipping section not found)"}
    beat(db, ny(19, 5), sites={"depop": failed, "vinted": {"kind": "owner", "owner": True, "since": iso(ny(16, 30))}})
    assert stalls.sites_blocked(db, ny(19, 6), "live") == ["depop|" + iso(ny(17, 0)), "vinted|" + iso(ny(16, 30))]
    assert texts(sent)[1:] == [
        "⛔ Depop has been blocked since 5:00 PM (paused: its sell form changed (shipping section not found)) — holding 2 "
        "items waiting to post and 1 take-down.",
        "⛔ Vinted has been blocked since 4:30 PM (paused by you) — nothing waiting on it yet."]


def test_a_stale_heartbeat_or_no_pause_is_never_a_block(db, live, sent):
    login = {"kind": "account", "page": "login", "since": iso(ny(14, 40))}
    beat(db, ny(16, 35), sites={"depop": login})
    assert stalls.sites_blocked(db, ny(16, 56), "live") == []                 # 21 minutes old: unknown now
    for sites in ({}, {"depop": {"kind": "account"}}, {"depop": "paused"}, {"mercari": login}):
        beat(db, ny(17, 0), sites=sites)
        assert stalls.sites_blocked(db, ny(17, 1), "live") == [], sites
    assert sent == []


def test_a_block_counts_working_time_and_rests_in_the_quiet_hours(db, live, sent):
    login = {"kind": "account", "page": "captcha", "since": iso(ny(7, 0))}
    beat(db, ny(8, 25), sites={"vinted": login})
    assert stalls.sites_blocked(db, ny(8, 29), "live") == []                  # 1 h 29 of work
    beat(db, ny(14, 20), sites={"vinted": login})
    assert stalls.sites_blocked(db, ny(14, 25), "live") == []                 # starting back
    beat(db, ny(14, 29), sites={"vinted": login})
    assert stalls.sites_blocked(db, ny(14, 30), "live") == ["vinted|" + iso(ny(7, 0))]   # 7:00–8:30 + 2:00–2:30
    assert texts(sent) == ["⛔ Vinted has been blocked since 7:00 AM (shows a CAPTCHA) — nothing waiting on it yet."]


# --- 🔌 the battery -----------------------------------------------------------------------------------------------

def test_a_low_battery_is_said_once_per_discharge(db, live, sent):
    beat(db, ny(16, 0), battery={"percent": 44, "ac": False})
    assert stalls.battery_low(db, ny(16, 1), "live") == "ok"
    beat(db, ny(16, 15), battery={"percent": 18, "ac": False})
    assert stalls.battery_low(db, ny(16, 16), "live") == "said"
    assert sent == [("ops", "🔌 Plug in her Mac — 18% battery", False)]
    beat(db, ny(16, 30), battery={"percent": 11, "ac": False})
    assert stalls.battery_low(db, ny(16, 31), "live") == "said_before"        # the same discharge
    beat(db, ny(16, 45), battery={"percent": 12, "ac": True})
    assert stalls.battery_low(db, ny(16, 46), "live") == "ok"                 # on power: a new episode next time
    beat(db, ny(22, 30), battery={"percent": 19.6, "ac": False})
    assert stalls.battery_low(db, ny(22, 31), "live") == "ok"                 # 20%: not under it
    beat(db, ny(22, 45), battery={"percent": 17.4, "ac": False})
    assert stalls.battery_low(db, ny(22, 46), "live") == "said"
    assert sent[-1] == ("ops", "🔌 Plug in her Mac — 17% battery", True)      # 10 PM – 7 AM: silent


@pytest.mark.parametrize("battery", [None, {}, {"percent": 10}, {"ac": False}, {"percent": "10", "ac": False},
                                     {"percent": True, "ac": False}, {"percent": 10, "ac": "no"},
                                     {"percent": float("nan"), "ac": False}])
def test_a_battery_the_heartbeat_doesnt_describe_is_never_said(db, live, sent, battery):
    beat(db, ny(16, 0), **({"battery": battery} if battery is not None else {}))
    assert stalls.battery_low(db, ny(16, 1), "live") in ("unknown", "ok") and sent == []


def test_the_battery_rests_in_the_quiet_hours_and_needs_a_fresh_heartbeat(db, live, sent):
    beat(db, ny(8, 25), battery={"percent": 9, "ac": False})
    assert stalls.battery_low(db, ny(8, 35), "live") == "quiet"
    assert stalls.battery_low(db, ny(14, 35), "live") == "unknown"            # that picture is six hours old
    beat(db, ny(16, 0), battery={"percent": 9, "ac": False})
    assert stalls.battery_low(db, ny(16, 21), "live") == "unknown" and sent == []


# --- every rule: off, and the quiet hours ---------------------------------------------------------------------------

def test_off_mode_says_nothing(db, sent):
    beat(db, ny(16, 0), battery={"percent": 5, "ac": False}, deploy={"rc": 1, "at": iso(ny(15, 59))})
    item(db, "i_off", ny(15, 0), poshmark="queued")
    assert stalls.run(db, ny(16, 1), "off") == {}
    assert timers.every_5_min(db, ny(16, 1), "off") == {"mode": "off"} and sent == []


def test_nothing_is_said_while_the_mac_is_quiet_on_purpose(db, live, sent):
    beat(db, ny(8, 20), services=poster(False, ny(7, 0)), battery={"percent": 5, "ac": False},
         deploy={"rc": 1, "at": iso(ny(8, 19))},
         sites={"depop": {"kind": "account", "page": "login", "since": iso(ny(5, 0))}})
    item(db, "i_qh", ny(7, 0), poshmark="queued")
    upload(db, "2026-11-26_070000_qh", ny(7, 1))
    for h, m in ((8, 31), (10, 0), (13, 59), (14, 15)):
        out = timers.every_5_min(db, ny(h, m))
        assert out["mac"] == "quiet" and out["stalls"] == {"shares": [], "priced": [], "deploy": [], "blocked": [],
                                                           "battery": "quiet", "orders": []}, (h, m)
    assert sent == []


# --- the 9 PM line's count of the day -----------------------------------------------------------------------------

def test_the_9_pm_line_counts_the_day_and_names_a_paused_site(db, live, sent):
    yesterday = date(2026, 11, 25)
    for sid, outcome, test in (("2026-11-26_101500_a", "carded", 0), ("2026-11-26_151500_b", None, 0),
                               ("2026-11-26_160000_c", "repeat", 0), ("2026-11-26_170000_d", "carded", 1),
                               ("2026-11-25_200000_e", "carded", 0)):
        ledger(db, sid, ny(15, 0), outcome=outcome, test=test)
    upload(db, "2026-11-26_190000_f", ny(19, 1))                              # in Azure only
    upload(db, "2026-11-26_101500_a", ny(10, 16), fetched=ny(14, 5))          # the same share as the ledger's
    item(db, "i_1", ny(15, 0), poshmark=("posted", None, ny(15, 10)), ebay=("posted", None, ny(15, 12)),
         depop=("posted", None, ny(15, 11)), vinted="queued")
    item(db, "i_2", ny(16, 0), poshmark=("sold", None, ny(16, 9)), ebay=("posted", None, ny(16, 12)), vinted="queued")
    item(db, "i_3", ny(17, 0), poshmark="queued", vinted="queued")            # priced, live nowhere: waiting
    item(db, "i_y", ny(15, 0, yesterday), poshmark=("posted", None, ny(15, 10, yesterday)))
    item(db, "i_t", ny(15, 0), test=1, poshmark=("posted", None, ny(15, 10)))
    beat(db, ny(20, 55), ebay={"on": True},
         sites={"vinted": {"kind": "account", "page": "login", "owner": False, "since": iso(ny(13, 4))}})
    line = watch.evening_line(db, ny(21, 5), "live")
    first, second, sites = line.split("\n")
    assert first.startswith("📊 Today: ") and sites.startswith("Sites: ")
    assert second == ("Today: 3 shared · 3 priced · 2 posted on Poshmark, 2 eBay, 1 Depop, 0 Vinted (signed out) · "
                      "1 waiting")


def test_the_9_pm_count_of_a_quiet_day(db, live, sent):
    assert stalls.today_line(db, "2026-11-26", ny(21, 5)) == ("Today: 0 shared · 0 priced · 0 posted on Poshmark, "
                                                             "0 Depop, 0 Vinted · 0 waiting")
    beat(db, ny(20, 0), sites={"depop": {"kind": "site", "owner": True, "since": iso(ny(19, 0))},
                               "poshmark": {"kind": "account", "page": "captcha", "since": iso(ny(19, 0))},
                               "vinted": {"kind": "site", "reason": "x", "since": iso(ny(19, 0))}})
    assert stalls.today_line(db, "2026-11-26", ny(21, 5)) == ("Today: 0 shared · 0 priced · 0 posted on Poshmark "
                                                             "(CAPTCHA), 0 Depop (paused by you), 0 Vinted (paused) · "
                                                             "0 waiting")
