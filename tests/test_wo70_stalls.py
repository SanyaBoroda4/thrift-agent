"""WO70 (live 2026-11-26: she shared 9 items from 2:06 PM and nothing went up) — each break found, as a test that fails
on the code of that afternoon:
- the memory gate held every new listing at pressure "warning", for good, telling nobody;
- a photo sheet ([Wrong photos]) left unanswered held her lane: three price cards were never sent;
- 13 of a share's 14 photos were Nov 1's again: the late-photo look took them for late photos, every two minutes,
  35 "repeat share" batches (an in-place batch archived again under a new name);
- a failed deploy left the poster stopped (START_ON_FAIL=0) for 3 h 20 min;
- the heartbeat lacked what thrift-api's stall nets need (services, the deploy, the battery, memory, the extension)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from thrift_agent import approve, cli, memory, pipeline
from thrift_agent.config import Settings, settings
from thrift_agent.db import DB

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "state.db")


# ---------------------------------------------------------------- the memory gate

def test_at_warning_a_listing_waits_five_minutes_at_most_then_goes_once_said(db):
    t0 = 1_800_000_000.0
    ok, why = memory.may_start(db, "poshmark", level=2, wall=t0)
    assert ok is False and "short of memory (pressure warning)" in why
    assert memory.may_start(db, "poshmark", level=2, wall=t0 + 120)[0] is False
    assert memory.may_start(db, "poshmark", level=2, wall=t0 + memory.WARNING_WAIT + 1) == (True, "")
    assert memory.may_start(db, "poshmark", level=2, wall=t0 + memory.WARNING_WAIT + 60) == (True, "")
    overrides = db.conn.execute("SELECT COUNT(*) FROM events WHERE kind='memory_override'").fetchone()[0]
    assert overrides == 1                                              # one event per wait
    assert memory.beat(db)["waiting"] == []                            # it goes: no longer "waiting"


def test_at_critical_it_still_waits_and_normal_ends_the_wait(db):
    t0 = 1_800_000_000.0
    memory.may_start(db, "ebay", level=4, wall=t0)
    assert memory.beat(db)["waiting"] == ["ebay"]
    assert memory.may_start(db, "ebay", level=4, wall=t0 + 3600)[0] is False     # her laptop first, as WO54 §4
    assert memory.may_start(db, "ebay", level=1, wall=t0 + 3700) == (True, "")
    ok, _ = memory.may_start(db, "ebay", level=2, wall=t0 + 3800)       # a new wait starts its own clock
    assert ok is False


# ---------------------------------------------------------------- a photo sheet never holds her lane for good

def _regroup_and_three_cards(db):
    bid = db.add_batch("/x/share-1", 14)
    db.set_batch(bid, status="regroup")
    db.add_outbox("1", 2179, "regroup", bid, "the photo sheet")
    later = []
    for n in range(3):
        b2 = db.add_batch(f"/x/share-{n + 2}", 6)
        db.set_batch(b2, status="split")
        iid = db.add_item(b2, 1, ".")
        db.set_item(iid, status="awaiting_price")
        later.append(iid)
    return bid, later


def test_a_photo_sheet_unanswered_15_minutes_lets_the_next_cards_go(db):
    bid, later = _regroup_and_three_cards(db)
    assert approve.open_message(db) is not None                        # at first it is her open message
    assert approve.next_up(db) == ("regroup", bid)
    old = (datetime.now(timezone.utc) - approve.REGROUP_HOLD - timedelta(minutes=1)).isoformat(timespec="seconds")
    db.conn.execute("UPDATE outbox SET sent_at=? WHERE kind='regroup'", (old,))
    assert approve.open_message(db) is None                            # it holds the lane no more …
    assert approve.next_up(db) == ("item", later[0])                   # … the next card goes
    row = db.conn.execute("SELECT resolved_at FROM outbox WHERE kind='regroup'").fetchone()
    assert row["resolved_at"] is None                                  # … and her reply to the sheet still works
    assert approve.queue(db)[-1] == ("regroup", bid)                   # it waits behind everything else


# ---------------------------------------------------------------- the late-photo loop

def _env(tmp_path):
    base = settings().data
    data = {**base, "paths": {k: str(tmp_path / k) for k in base["paths"]}}
    data["paths"]["db"] = str(tmp_path / "state.db")
    s = Settings(data)
    s.ensure_dirs()
    return s, DB(s.path("db"))


def _jpeg(p: Path) -> None:
    from PIL import Image
    Image.new("RGB", (40, 50), (120, 30, 40)).save(p, "JPEG")


def test_photos_the_memory_judged_at_intake_are_never_late_photos(tmp_path):
    s, db = _env(tmp_path)
    arch = pipeline.uploads_dir(s) / pipeline.UPLOADS_ARCHIVE / "20261126_2026-11-26_143547_1151"
    arch.mkdir(parents=True)
    names = ["IMG_0755.jpg"] + [f"IMG_08{n:02d}.jpg" for n in range(7, 20)]
    for n in names:
        _jpeg(arch / n)
    bid = db.add_batch(str(pipeline.uploads_dir(s) / "2026-11-26_143547_1151"), 14)
    db.set_batch(bid, status="split")
    db.log(bid, "photos_known", {"folder": arch.name, "known": names[1:]})     # Nov 1's photos again
    db.log(bid, "batch_prepped", {"names": ["IMG_0755.jpg"]})                   # the one new photo
    db.log(bid, "archived", {"dest": str(arch)})
    assert pipeline.late_photos(s, db) == []                           # nothing "late": no repeat-share batch
    assert db.conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1


def test_an_in_place_batch_is_never_archived_again_under_a_new_name(tmp_path):
    s, db = _env(tmp_path)
    arch = pipeline.uploads_dir(s) / pipeline.UPLOADS_ARCHIVE / "20261126_2026-11-26_143547_1151"
    arch.mkdir(parents=True)
    _jpeg(arch / "IMG_0807.jpg")
    nid = db.add_batch(f"{arch}#143936", 1)
    assert pipeline.archive_share(s, db, nid, arch) is None
    assert arch.is_dir() and [p.name for p in arch.parent.iterdir()] == [arch.name]     # where it was, no new name
    kept = db.conn.execute("SELECT detail FROM events WHERE kind='archive_kept'").fetchone()
    assert kept is not None and not db.conn.execute("SELECT 1 FROM events WHERE kind='archived'").fetchone()
    # a share from the inbox / uploads is still archived as before
    up = pipeline.uploads_dir(s) / "2026-11-26_150020_9384"
    up.mkdir(parents=True)
    _jpeg(up / "IMG_0900.jpg")
    b2 = db.add_batch(str(up), 1)
    dest = pipeline.archive_share(s, db, b2, up)
    assert dest is not None and dest.parent.name == pipeline.UPLOADS_ARCHIVE and not up.exists()


# ---------------------------------------------------------------- a failed deploy never leaves the agent stopped

def test_the_deploy_wrapper_always_starts_the_poster_and_records_the_result():
    script = (ROOT / "deploy" / "deploy_wrapper.sh").read_text(encoding="utf-8")
    code = "\n".join(line for line in script.splitlines() if not line.lstrip().startswith("#"))
    assert "START_ON_FAIL" not in code                                  # no way to leave it stopped
    after = code[code.index('bash deploy/mac_deploy.sh "$before"'):]
    assert "bash deploy/services.sh start poster" in after             # started whatever rc was …
    assert 'if [ "$rc" -ne 0 ]' not in after.split("bash deploy/services.sh start poster")[0]   # … unconditionally
    assert "last_deploy.json" in after and "didn't go in" in after     # the heartbeat's record, ONE private line
    setup = (ROOT / "deploy" / "mac_setup.sh").read_text(encoding="utf-8")
    assert 'mv -f "$HOME/thrift/deploy_wrapper.sh.new" "$HOME/thrift/deploy_wrapper.sh"' in setup


# ---------------------------------------------------------------- the heartbeat carries the stall facts

def test_the_heartbeat_carries_what_the_stall_nets_need(db):
    from thrift_agent import daily
    daily.poster_beat(db, pid=1, live=True, busy=None, next_at=None, paused=None, stopped=None)
    memory.may_start(db, "poshmark", level=2)
    facts = cli._stall_facts(db)
    assert facts["services"]["worker"] is True and facts["services"]["poster"]["running"] is True
    assert facts["memory"]["waiting"] == ["poshmark"]
    assert facts["ext"] == {"link": None, "installed": None}           # unknown off the Mac: never an alarm
    assert "deploy" not in facts and "battery" not in facts            # nothing read from this machine in a test


# ---------------------------------------------------------------- the model's API away: tried again, never lost

class Overloaded(Exception):
    status_code = 529


def test_a_share_the_models_api_refused_is_tried_again_later_never_failed_for_good(db, monkeypatch):
    said = []
    monkeypatch.setattr(cli.notify, "say", said.append)
    monkeypatch.setattr(cli.alerts, "once", lambda db_, text: said.append(text))
    bid = db.add_batch("/x/share", 6)
    t0 = 1_800_000_000.0
    monkeypatch.setattr(cli.time, "time", lambda: t0)

    def boom():
        raise Overloaded("Error code: 529 — overloaded")
    cli._guard(db, bid, boom, lambda: db.set_batch(bid, status="failed"))
    assert db.batch(bid)["status"] == "new" and said == []              # not failed, nothing said
    assert cli.waiting_retry(db, bid, t0 + 60) and not cli.waiting_retry(db, bid, t0 + cli.RETRY_WAITS[0] + 1)
    for n in range(1, len(cli.RETRY_WAITS)):                              # the next tries fail too
        cli._guard(db, bid, boom, lambda: db.set_batch(bid, status="failed"))
    assert db.batch(bid)["status"] == "new"
    cli._guard(db, bid, boom, lambda: db.set_batch(bid, status="failed"))  # its tries spent: set aside, said once
    assert db.batch(bid)["status"] == "failed"
    assert any("couldn't be processed after 5 tries" in x for x in said)


def test_a_retried_share_waits_behind_the_others_and_a_real_bug_still_fails_at_once(db, monkeypatch):
    monkeypatch.setattr(cli.alerts, "once", lambda db_, text: None)
    a, b = db.add_batch("/x/a", 6), db.add_batch("/x/b", 6)
    cli._guard(db, a, lambda: (_ for _ in ()).throw(Overloaded("529")), lambda: db.set_batch(a, status="failed"))
    assert [ref for _, ref in approve.processing_order(db)] == [b, a]   # the waiting one never holds the next
    cli._guard(db, b, lambda: (_ for _ in ()).throw(KeyError("a bug")), lambda: db.set_batch(b, status="failed"))
    assert db.batch(b)["status"] == "failed"                            # a bug isn't retried blindly
    assert cli.transient(type("APIConnectionError", (Exception,), {})()) and not cli.transient(ValueError("x"))


# ---------------------------------------------------------------- WO69's quiet logic, asked by WO70 §2

def _ny(h, mi=0, d=26):
    from zoneinfo import ZoneInfo
    return datetime(2026, 11, d, h, mi, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)


@pytest.mark.quiet_on
def test_signin_ends_with_the_quiet_window_at_2_pm_at_the_latest(db):
    from thrift_agent import quiet, quietctl
    quiet.set_signin(db, _ny(10, 40))
    assert quiet.state(_ny(13, 59), db) == "signin" and quietctl.decide(_ny(13, 59), db, stopped=True) == "signin"
    assert quiet.state(_ny(14, 0), db) == "open" and not quiet.signin(_ny(14, 0), db)
    assert quietctl.decide(_ny(14, 0), db, stopped=True) == "start"          # 2:00 PM starts everything as always


@pytest.mark.quiet_on
def test_post_now_holds_until_midnight_and_the_tick_never_stops_a_poster_outside_the_quiet_hours(db):
    from thrift_agent import quiet, quietctl
    quiet.set_post_now(db, _ny(11, 40))
    for h, mi in ((11, 41), (13, 59), (14, 2), (20, 0), (23, 59)):
        assert quiet.state(_ny(h, mi), db) in ("lifted", "open")
        assert quietctl.decide(_ny(h, mi), db) == "none"                     # never "stop" on a lifted day
    assert quiet.state(_ny(8, 31, d=27), db) == "quiet"                      # the next day's window is quiet again
    for h in (14, 16, 19, 22, 2, 7):                                         # an ordinary day, outside the window
        assert quietctl.decide(_ny(h, d=28), db) in ("none", "start")
