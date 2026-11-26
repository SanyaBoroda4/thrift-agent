"""WO42 → WO53 §4 → WO70 §3: the Mac's heartbeat missing for 15 minutes (+ the slack of its own 15-minute beat) between
08:00 and 23:00 local → ONE private 🛑 line per outage in plain words (what to check), nothing at night (said in the
morning if it is still silent), ONE line when it is back (the shares waiting in Azure)."""
from datetime import timedelta

import pytest
from apitools import NOW, texts

from thrift_api import core, timers

OFFLINE = ("🛑 The agent isn't running on the Mac since 11:00 AM (asleep or off). Is it plugged in, with the lid open? "
           "Her photos are safe in the cloud and will go up when it's back.")


@pytest.fixture
def live(db, monkeypatch, no_quiet_hours):      # 11:00 AM: WO54 quiet hours off (test_api_wo54_quiet.py)
    monkeypatch.setenv("SALES_MODE", "live")
    core.put_setting(db, "go_live_at", "2026-10-01T00:00:00+00:00")


def test_the_mac_silent_twenty_daytime_minutes_is_told_once_per_outage_and_its_return_once(db, live, sent):
    assert timers.every_5_min(db, NOW)["mac"] == "never"                        # never beat: nothing missed
    core.heartbeat(db, "mac", {}, NOW)                                          # Thu Oct 8, 11:00 AM New York
    assert timers.mac_watch(db, NOW + timedelta(minutes=20), "live") == "ok"    # 15 + its beat's 5 minutes of slack
    assert timers.every_5_min(db, NOW + timedelta(minutes=21))["mac"] == "offline"
    for minutes in (46, 120, 300):
        assert timers.mac_watch(db, NOW + timedelta(minutes=minutes), "live") == "offline"
    assert sent == [("ops", OFFLINE, False)]                                    # once per outage, the private chat
    core.heartbeat(db, "mac", {}, NOW + timedelta(hours=6))                     # 5:00 PM: back
    assert timers.mac_watch(db, NOW + timedelta(hours=6, minutes=1), "live") == "back"
    assert timers.mac_watch(db, NOW + timedelta(hours=6, minutes=2), "live") == "ok"
    assert texts(sent) == [OFFLINE, "Mac back at 5:00 PM."]                     # one line for the return
    assert timers.mac_watch(db, NOW + timedelta(hours=6, minutes=21), "live") == "offline"   # a new outage, 5:21 PM
    assert texts(sent)[-1] == ("🛑 The agent isn't running on the Mac since 5:00 PM (asleep or off). Is it plugged in, "
                               "with the lid open? Her photos are safe in the cloud and will go up when it's back.")


def test_the_return_names_the_shares_waiting_in_azure(db, live, sent, monkeypatch):
    core.heartbeat(db, "mac", {}, NOW)
    timers.mac_watch(db, NOW + timedelta(minutes=40), "live")                   # said
    monkeypatch.setattr(timers.uploads, "pending", lambda db_: {"shares": [{"test": False}, {"test": False},
                                                                           {"test": True}]})
    core.heartbeat(db, "mac", {}, NOW + timedelta(hours=10, minutes=12))        # 9:12 PM
    assert timers.mac_watch(db, NOW + timedelta(hours=10, minutes=13), "live") == "back"
    assert texts(sent)[-1] == "Mac back at 9:12 PM — 2 shares waiting, working on them."

def test_a_night_outage_is_told_in_the_morning(db, live, sent):
    core.heartbeat(db, "mac", {}, NOW + timedelta(hours=10))                    # 9:00 PM
    assert timers.mac_watch(db, NOW + timedelta(hours=12, minutes=30), "live") == "night"   # 11:30 PM: nothing
    assert timers.mac_watch(db, NOW + timedelta(hours=19), "live") == "night"               # 6:00 AM
    assert sent == []
    assert timers.mac_watch(db, NOW + timedelta(hours=21, minutes=15), "live") == "offline"  # 8:15 AM
    assert texts(sent) == ["🛑 The agent isn't running on the Mac since Thu Oct 8, 9:00 PM EDT (asleep or off). Is it "
                           "plugged in, with the lid open? Her photos are safe in the cloud and will go up when it's "
                           "back."]
    assert timers.mac_watch(db, NOW + timedelta(hours=22), "live") == "offline" and len(sent) == 1
