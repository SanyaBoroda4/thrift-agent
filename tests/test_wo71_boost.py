"""WO71's speed-up (Alex, 2026-11-29: "relist every item that's due now by tomorrow morning … for today and tomorrow
only, then back to 10 a day from Tuesday. Keep everything else … if a site starts refusing, slow that site back to its
old pace and tell me. Send me a progress line in the private chat every 2 hours"): the boost's days start every item
due; a delete is made only while its new listing can go up today (the site's daily cap, 3 kept for her new items); a
site that pushes back goes back to its old pace with ONE private line; the progress line every 2 hours; the day's group
line waits for the boost's items and stays under Telegram's limit. The stand-ins are test_wo71_relist.py's."""
from datetime import timedelta

import pytest
from test_wo41 import NOW, iso
from test_wo71_relist import (_clock_at_now, db, events, posted_again, s, said, site_row, sites, states,  # noqa: F401
                              turn, up)

from thrift_agent import crosslist
from thrift_agent import relistcycle as rc

# WO74 §8 5: Poshmark is never relisted any more — these test the 30-day cycle's machinery (Depop, Vinted and
# eBay still use it) with Poshmark as their example site, so Poshmark's relists stay on here
pytestmark = pytest.mark.posh_relists

TODAY, TOMORROW, DAY_AFTER = "2026-11-20", "2026-11-21", "2026-11-22"      # NOW is 10:00 AM New York on the 20th


@pytest.fixture(autouse=True)
def _not_quiet(s):
    s.data["quiet"] = {**(s.data.get("quiet") or {}), "enabled": False}


@pytest.fixture
def boosted(s):
    s.data["relist_cycle"]["boost"] = {"per_day": "all", "from": TODAY, "until": TOMORROW}
    return s


def test_the_boost_starts_every_item_due_on_its_days_and_ten_a_day_after(boosted, db, sites, said):
    items = [up(db, seq=n, days=60 - n, on=("depop",)) for n in range(1, 14)]
    assert rc.per_day(boosted, NOW) == rc.BOOST_ALL and rc.per_day(boosted, NOW + timedelta(days=1)) == rc.BOOST_ALL
    assert rc.per_day(boosted, NOW + timedelta(days=2)) == 10                     # the day after: back to 10
    assert sorted(rc.plan(boosted, db, NOW)) == sorted(items)                     # all 13, not 10
    later = [up(db, seq=n, days=45, on=("depop",)) for n in range(20, 33)]
    assert len(rc.plan(boosted, db, NOW + timedelta(days=2))) == 10               # Sunday: 10 again
    assert rc.doctor_lines(boosted, db, NOW)[-1].startswith("  ⏩ speed-up: all due a day, 2026-11-20 – 2026-11-21")
    assert len(later) == 13


def test_a_delete_waits_while_the_sites_new_listings_for_today_are_taken(boosted, db, sites, said):
    """A relist's new listing counts toward the site's daily cap: deleting past it would leave the item off the site
    until midnight (and the brake would stop everything) — 3 of the 25 stay for her new items."""
    boosted.data["marketplaces"]["depop"]["daily_cap"] = 5
    a, b = up(db, seq=1, days=41, on=("depop",)), up(db, seq=2, days=40, on=("depop",))
    for n in (90, 91):                                                            # two of today's listings already
        other = up(db, seq=n, days=1, on=("depop",))
        db.upsert_listing(other, "depop", posted_at=iso(NOW - timedelta(hours=1)))
    rc.plan(boosted, db, NOW)
    assert rc.cap_room(boosted, db, "depop", NOW) == 0                           # 5 − 2 − 3
    assert turn(boosted, db, "depop") is False and states(db, a) == {"depop": "due"} and sites["depop"].deletes == []
    assert [e["site"] for e in events(db, "relist_held")] == ["depop"]
    assert turn(boosted, db, "depop", NOW + timedelta(minutes=5)) is False and len(events(db, "relist_held")) == 1
    # after midnight the new day has room: the delete goes ahead
    nxt = NOW + timedelta(hours=15)                                               # 1:00 AM the next day
    assert rc.cap_room(boosted, db, "depop", nxt) == 2
    assert turn(boosted, db, "depop", nxt) is True and states(db, a) == {"depop": "deleted"}
    assert states(db, b) == {"depop": "due"}                                      # still one off a site at a time


def test_a_site_that_pushes_back_goes_back_to_its_old_pace_and_says_so_once(boosted, db, sites, said, monkeypatch):
    monkeypatch.setattr(rc, "PER_DAY", 1)                                         # its old pace: 1 a day, here
    a, b = up(db, seq=1, days=41, on=("vinted", "depop")), up(db, seq=2, days=40, on=("vinted", "depop"))
    rc.plan(boosted, db, NOW)
    assert turn(boosted, db, "vinted") is True and states(db, a)["vinted"] == "deleted"
    db.upsert_listing(a, "vinted", status="failed",
                      error="Vinted refused the form: You've reached the daily limit of new items")
    t = NOW + timedelta(minutes=20)
    assert rc.pushback(boosted, db, t) == ["vinted"]
    assert said.ops[-1] == ("🐢 Vinted pushed back on the fresh listings (it refused a fresh listing: Vinted refused the "
                            "form: You've reached the daily limit of new items) — its relists are back to 1 a day; "
                            "Poshmark and Depop go on with all of theirs.")
    assert rc.pushback(boosted, db, t + timedelta(minutes=5)) == [] and len([x for x in said.ops if "🐢" in x]) == 1
    posted_again(db, a, "vinted", t + timedelta(minutes=30))
    assert turn(boosted, db, "vinted", t + timedelta(minutes=31)) is True        # a's new listing followed …
    assert rc.hold(boosted, db, "vinted", t + timedelta(minutes=31)).startswith("Vinted is back to its old pace")
    assert turn(boosted, db, "vinted", t + timedelta(minutes=32)) is False and states(db, b)["vinted"] == "due"
    assert turn(boosted, db, "depop", t + timedelta(minutes=32)) is True          # the others go on
    assert rc.hold(boosted, db, "vinted", NOW + timedelta(days=1)) is None        # the next day: its old pace again


def test_a_failure_of_our_own_making_is_no_push_back(boosted, db, sites, said):
    a = up(db, seq=1, days=41, on=("vinted",))
    rc.plan(boosted, db, NOW)
    turn(boosted, db, "vinted")
    db.upsert_listing(a, "vinted", status="failed", error="Mismatch: brand shown List without brand (plan Alo Yoga)")
    assert rc.pushback(boosted, db, NOW + timedelta(minutes=20)) == [] and rc.slowed(db) == {}


def test_a_site_stopped_by_a_check_page_while_the_boost_runs_is_slowed(boosted, db, sites, said):
    up(db, seq=1, days=41, on=("depop",))
    rc.plan(boosted, db, NOW)
    crosslist.block(db, "depop", "Depop shows a CAPTCHA", "captcha")
    assert rc.pushback(boosted, db, NOW) == ["depop"]
    assert "it shows a sign-in / CAPTCHA / check page" in rc.slowed(db)["depop"]["why"]


def test_no_push_back_is_looked_for_outside_the_boosts_days(s, db, sites, said):
    up(db, seq=1, days=41, on=("depop",))
    rc.plan(s, db, NOW)
    crosslist.block(db, "depop", "Depop shows a CAPTCHA", "captcha")
    assert rc.pushback(s, db, NOW) == [] and rc.slowed(db) == {}


def test_the_progress_line_every_two_hours_and_once_more_when_all_are_done(boosted, db, sites, said):
    a, b = up(db, seq=1, days=41, on=("poshmark", "depop")), up(db, seq=2, days=40, on=("poshmark", "depop"))
    rc.plan(boosted, db, NOW)
    first = rc.progress(boosted, db, NOW)
    assert first == "♻️ Relisted 0 of 2 · Poshmark 0 · Depop 0 · Vinted 0 · waiting: 4 in line (Poshmark 2, Depop 2)"
    assert said.ops == [first]
    assert rc.progress(boosted, db, NOW + timedelta(hours=1)) is None            # every 2 hours, not sooner
    turn(boosted, db, "depop")                                                    # a's Depop deleted …
    posted_again(db, a, "depop", NOW + timedelta(minutes=5))
    turn(boosted, db, "depop", NOW + timedelta(minutes=6))                        # … and up again
    second = rc.progress(boosted, db, NOW + timedelta(hours=2, minutes=1))
    assert second.startswith("♻️ Relisted 1 of 2 · Poshmark 0 · Depop 1 · Vinted 0 · waiting: 3 in line")
    for iid in (a, b):                                                            # every site of both settled
        for mp in ("poshmark", "depop"):
            row = site_row(db, iid, mp)
            if row["state"] != "relisted":
                rc._set(db, row, state="relisted")
    done = rc.progress(boosted, db, NOW + timedelta(hours=2, minutes=10))         # at once: the last line
    assert done == "♻️ Relisted 2 of 2 · Poshmark 2 · Depop 2 · Vinted 0 · all done ✓"
    assert rc.progress(boosted, db, NOW + timedelta(hours=6)) is None and said.ops[-1] == done


def test_no_progress_line_without_the_boost(s, db, sites, said):
    up(db, seq=1, days=41, on=("depop",))
    rc.plan(s, db, NOW)
    assert rc.progress(s, db, NOW) is None and said.ops == []


def test_the_days_group_line_stays_under_telegrams_limit(boosted, db, sites, said, monkeypatch):
    items = [up(db, seq=n, days=50 - n, on=("depop",)) for n in range(1, 5)]
    rc.plan(boosted, db, NOW)
    for iid in items:
        row = site_row(db, iid, "depop")
        posted_again(db, iid, "depop", NOW + timedelta(minutes=5))
        rc._set(db, row, state="relisted", posted_at=iso(NOW + timedelta(minutes=5)))
    full = rc.day_line(boosted, db, NOW + timedelta(minutes=10))
    monkeypatch.setattr(rc, "LINE_MAX", len(full) - 10)
    cut = rc.day_line(boosted, db, NOW + timedelta(minutes=10))
    assert cut.startswith("♻️ Fresh listings today, 4 items (her prices): ") and "; and 1 more" in cut
    assert len(cut) <= len(full)


def test_the_days_group_line_waits_for_the_boosts_items_started_yesterday(boosted, db, sites, said):
    a, b = up(db, seq=1, days=41, on=("depop",)), up(db, seq=2, days=40, on=("depop",))
    rc.plan(boosted, db, NOW)
    nxt = NOW + timedelta(hours=16)                                               # 2:00 AM the next day
    turn(boosted, db, "depop", nxt)
    posted_again(db, a, "depop", nxt + timedelta(minutes=2))
    turn(boosted, db, "depop", nxt + timedelta(minutes=3))                        # a relisted after midnight
    assert rc.announce(boosted, db, nxt + timedelta(minutes=4)) is None          # b (started yesterday) still to go
