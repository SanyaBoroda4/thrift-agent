"""WO71's brake (Alex, 2026-11-27, before the 30-day relist ran unattended at night): an item off a site for more than
2 hours after its delete, or 2 relists failed in one New York day → the cycle pauses itself — nothing more deleted, no
new item started; the listings already deleted still go up from the queue; ONE private line says why; "resume
relists" (or `thrift relist-cycle --resume`) lets it go on. And ONE item off a site at a time: the next listing there
is deleted only once the last one's new listing is up. The stand-ins are test_wo71_relist.py's."""
from datetime import timedelta

import pytest
from test_wo41 import NOW, iso
from test_wo71_relist import (_clock_at_now, db, events, posted_again, s, said, site_row, sites, states,  # noqa: F401
                              turn, up)

from thrift_agent import pricedrop
from thrift_agent import relistcycle as rc

# WO74 §8 5: Poshmark is never relisted any more — these test the 30-day cycle's machinery (Depop, Vinted and
# eBay still use it) with Poshmark as their example site, so Poshmark's relists stay on here
pytestmark = pytest.mark.posh_relists


@pytest.fixture(autouse=True)
def _not_quiet(s):
    """The stand-in clock (10:00 AM New York) lies in the owner's quiet hours: the two hours count active time only —
    tested on its own below."""
    s.data["quiet"] = {**(s.data.get("quiet") or {}), "enabled": False}


def test_one_item_off_a_site_at_a_time(s, db, sites, said):
    """A queue that stalls strands one item, never ten (live 2026-11-27: Depop's ten deletes in two minutes while its
    new listings waited for memory)."""
    first, second = up(db, seq=1, days=41, on=("depop",)), up(db, seq=2, days=40, on=("depop",))
    rc.plan(s, db, NOW)
    assert turn(s, db, "depop") is True and states(db, first) == {"depop": "deleted"}
    assert turn(s, db, "depop") is False and states(db, second) == {"depop": "due"}    # waits for the first's
    assert len(sites["depop"].deletes) == 1
    posted_again(db, first, "depop", NOW + timedelta(minutes=5))
    assert turn(s, db, "depop", NOW + timedelta(minutes=6)) is True                # the first followed …
    assert turn(s, db, "depop", NOW + timedelta(minutes=6)) is True                # … then the next deleted
    assert states(db, second) == {"depop": "deleted"} and len(sites["depop"].deletes) == 2
    assert said.ops == []


def test_an_item_off_a_site_two_hours_after_its_delete_pauses_the_cycle(s, db, sites, said):
    """No new delete, no new item; the listings already deleted still go up (their price, the follow-up); ONE private
    line says why; 'resume relists' lets it go on, and an item still off gets the full two hours again."""
    first, second = up(db, seq=1, days=41, on=("poshmark", "depop")), up(db, seq=2, days=40, on=("poshmark", "depop"))
    rc.plan(s, db, NOW)
    assert turn(s, db, "poshmark") is True and turn(s, db, "depop") is True            # the first item's two deletes
    later = NOW + timedelta(hours=2, minutes=1)
    assert rc.guard(s, db, NOW + timedelta(hours=1, minutes=59)) is None
    posted_again(db, first, "depop", NOW + timedelta(minutes=10))                       # Depop's went up; Poshmark's waits
    assert turn(s, db, "depop", later) is True and states(db, first)["depop"] == "relisted"   # (the follow-up)
    assert turn(s, db, "depop", later) is False and states(db, second)["depop"] == "due"       # paused: nothing deleted
    assert len(said.ops) == 1 and said.ops[0].startswith("⏸ The 30-day relist paused itself at 12:01 PM: ")
    name = pricedrop.short_name(db, first)
    assert (f"{name} has been off Poshmark for 2 h 1 min since its delete (its new listing is still waiting in "
            "line)") in said.ops[0]
    assert said.ops[0].endswith("Nothing more is deleted and no new item is started; the listings already deleted "
                                "still go up from the queue. Reply “resume relists” here to start it again.")
    assert rc.price_for(db, first, "poshmark") == 40                     # its new listing still goes up at her price
    third = up(db, seq=3)
    assert rc.plan(s, db, later) == [] and rc.open_cycle(db, third) is None     # no new item while paused
    assert rc.guard(s, db, later + timedelta(hours=5)) is not None and len(said.ops) == 1   # said ONCE
    assert rc.doctor_lines(s, db, later)[1].startswith("  ⏸ paused itself at ")
    assert rc.beat(s, db, later)["paused"] is True
    # resumed: the first item's two hours start again; the second item's Depop goes ahead
    assert rc.resume(db, "chat", later) is not None and rc.paused(db) is None
    assert turn(s, db, "depop", later + timedelta(minutes=1)) is True and states(db, second)["depop"] == "deleted"
    posted_again(db, first, "poshmark", later + timedelta(minutes=2))
    assert turn(s, db, "poshmark", later + timedelta(minutes=3)) is True and states(db, first)["poshmark"] == "relisted"
    assert rc.guard(s, db, later + timedelta(minutes=30)) is None and len(said.ops) == 1
    assert [e["by"] for e in events(db, "relist_resumed")] == ["chat"] and len(events(db, "relist_paused")) == 1


def test_the_quiet_hours_do_not_count_toward_the_two_hours(s, db, sites, said, monkeypatch):
    from thrift_agent import quiet
    iid = up(db, on=("poshmark",))
    rc.plan(s, db, NOW)
    turn(s, db, "poshmark")
    monkeypatch.setattr(quiet, "active_seconds", lambda since, now, s=None, q=None: 3600.0)
    assert rc.guard(s, db, NOW + timedelta(hours=6)) is None and rc.off_too_long(s, db, NOW + timedelta(hours=6)) == []
    assert states(db, iid) == {"poshmark": "deleted"} and said.ops == []


def test_two_relists_failed_in_one_day_pause_the_cycle(s, db, sites, said):
    """A delete that didn't take, or a new listing the site refused after its old one was deleted — each counts once;
    the second in a New York day pauses the cycle. A publish being verified is never a failure."""
    a, b, c = (up(db, seq=n, days=43 - n, on=("vinted", "depop")) for n in (1, 2, 3))
    rc.plan(s, db, NOW)
    sites["depop"].gone = {"gone": False, "error": "the page reloaded during the take-down"}
    assert turn(s, db, "depop") is True and rc.paused(db) is None                    # 1: a's Depop delete
    assert turn(s, db, "depop", NOW + timedelta(minutes=31)) is True                 # a's again: the same one, once
    assert len(rc.failed_today(s, db, NOW + timedelta(minutes=31))) == 1 and rc.paused(db) is None
    assert turn(s, db, "vinted") is True and states(db, a)["vinted"] == "deleted"    # a's Vinted goes ahead …
    db.upsert_listing(a, "vinted", status="failed", error="Vinted refused the form: Fill in condition to continue")
    t = NOW + timedelta(minutes=40)
    assert turn(s, db, "vinted", t) is False                                          # 2: its new listing refused
    assert rc.paused(db) is not None and len(said.ops) == 1
    name = pricedrop.short_name(db, a)
    assert (f"2 relists failed today: {name} on Depop (the page reloaded during the take-down); {name} on Vinted "
            "(its new listing failed: Vinted refused the form: Fill in condition to continue)") in said.ops[0]
    assert states(db, b) == {"vinted": "due", "depop": "due"} and states(db, c) == {"vinted": "due", "depop": "due"}
    assert len(sites["depop"].deletes) == 2 and len(sites["vinted"].deletes) == 1
    rc.resume(db, "cli", t)
    db.upsert_listing(a, "vinted", status="failed", error="unconfirmed publish: Vinted's data doesn't show it yet")
    assert rc.guard(s, db, t + timedelta(minutes=1)) is None


def test_the_next_new_york_day_counts_from_zero(s, db, sites, said):
    a, b = up(db, seq=1, on=("depop",)), up(db, seq=2, on=("depop",))
    rc.plan(s, db, NOW)
    rc.note_failure(db, {"item_id": a, "marketplace": "depop", "cycle": 1}, "one", NOW - timedelta(days=1))
    rc.note_failure(db, {"item_id": b, "marketplace": "depop", "cycle": 1}, "two", NOW)
    assert len(rc.failed_today(s, db, NOW)) == 1 and rc.guard(s, db, NOW) is None


def test_a_delete_pressed_before_the_pause_still_goes_up_when_it_took(s, db, sites, said):
    """Paused while a pressed delete waits for its next look: gone by then → posted again; still there → never pressed
    again while paused."""
    a, b = up(db, seq=1, days=41, on=("poshmark",)), up(db, seq=2, days=40, on=("poshmark",))
    rc.plan(s, db, NOW)
    sites["poshmark"].gone = {"gone": False, "error": "Delete pressed, but Poshmark's public page still shows it"}
    assert turn(s, db, "poshmark") is True and site_row(db, a, "poshmark")["tries"] == 1
    rc.note_failure(db, site_row(db, b, "poshmark"), "another failure", NOW)
    t = NOW + timedelta(minutes=31)
    assert rc.guard(s, db, t) is not None                                    # 2 failed today: paused
    assert turn(s, db, "poshmark", t) is True and len(sites["poshmark"].deletes) == 1    # looked at, not pressed
    assert site_row(db, a, "poshmark")["skip_until"] == iso(t + timedelta(minutes=30))
    sites["poshmark"].seen = {"state": "gone", "why": "Poshmark's page answers 404"}
    t2 = t + timedelta(minutes=31)
    assert turn(s, db, "poshmark", t2) is True and states(db, a) == {"poshmark": "deleted"}
    assert db.listing(a, "poshmark")["status"] == "queued" and len(sites["poshmark"].deletes) == 1
    assert site_row(db, a, "poshmark")["deleted_at"] == iso(NOW)             # the brake's clock: the press
    assert states(db, b) == {"poshmark": "due"}


def test_resume_relists_in_the_private_chat_is_understood():
    for text in ("resume relists", "Resume relist", "resume the 30-day relists", "resume relisting", "restart relists!"):
        assert rc.RESUME.match(text), text
    for text in ("resume", "no relist", "relists resume please"):
        assert not rc.RESUME.match(text), text


def test_resume_relists_in_the_private_chat_releases_the_brake(s, db, sites, said, monkeypatch):
    """No message needs a terminal command: her (or Alex's) "resume relists" in the private chat, answered at once."""
    from thrift_agent import approve

    class Ops:
        def __init__(self):
            self.sent = []

        def send_message(self, text, reply_to=None, **_kw):
            self.sent.append(text)
            return len(self.sent)

    ops = Ops()
    monkeypatch.setattr(approve, "ops_bot_for", lambda *_: ops)
    iid = up(db, on=("poshmark",))
    rc.plan(s, db, NOW)
    rc.note_failure(db, {"item_id": iid, "marketplace": "poshmark", "cycle": 1}, "one", NOW)
    rc.note_failure(db, {"item_id": iid, "marketplace": "depop", "cycle": 1}, "two", NOW)
    assert rc.guard(s, db, NOW) is not None
    msg = {"message_id": 7, "chat": {"id": 1}, "from": {"id": 2}, "text": "Resume relists"}
    assert approve._route_ops(s, db, {"message": msg}) == "ops: resume relists (was paused)"
    assert rc.paused(db) is None and ops.sent[0].startswith("✓ The 30-day relist goes on — ")
    assert rc.guard(s, db, NOW + timedelta(minutes=1)) is None          # what made it pause no longer counts
