"""Her hand edits are the item's truth (the owner, 2026-11-27: "when she edits a listing's title, brand or description
by hand on any site, her version becomes the item's truth. Bring it to the other sites, and keep it on every relist.
Tell me in the private chat each time that happens."; thrift_agent/handedits.py). The sites are their readings: what
the photo check hands over from Poshmark's public JSON, Vinted's wardrobe and Depop's products JSON."""
import json
from types import SimpleNamespace

import pytest
from test_crosslist_flow import TITLE, _item, _settings
from test_wo41 import URLS

from thrift_agent import handedits, notify
from thrift_agent import relistsites as rs
from thrift_agent.db import DB, loads

HERS = "Tory Burch Minnie Red Suede Ballet Flats size 7.5"
DEPOP_TEXT = f"{TITLE}\n\nRed flats.\n\n#toryburch #flats"


@pytest.fixture
def s(tmp_path):
    s = _settings(tmp_path)
    s.data["hand_edits"] = {"enabled": True}
    return s


@pytest.fixture
def db(s):
    return DB(s.path("db"))


@pytest.fixture
def said(monkeypatch):
    out = SimpleNamespace(ops=[])
    monkeypatch.setattr(notify, "say", out.ops.append)
    return out


def live_everywhere(db) -> str:
    iid = _item(db)
    db.set_item(iid, status="posted")
    fields = {"depop": {"description": DEPOP_TEXT, "brand": "Tory Burch", "brand_candidates": ["Tory Burch"]},
              "vinted": {"title": TITLE, "description": "Red flats.", "brand": "Tory Burch"},
              "poshmark": {}}
    for site, url in URLS.items():
        db.upsert_listing(iid, site, status="posted", url=url, price=85, fields_json=fields.get(site) or {})
    return iid


def edits(db, iid, kind=None):
    rows = db.conn.execute("SELECT * FROM listing_edits WHERE item_id=? ORDER BY marketplace", (iid,)).fetchall()
    return {r["marketplace"]: json.loads(r["payload"]) for r in rows if kind is None or r["kind"] == kind}


def test_her_poshmark_title_becomes_the_items_own_and_goes_to_the_other_sites(s, db, said):
    iid = live_everywhere(db)
    seen = {"title": HERS, "description": "Red flats.", "brand": "Tory Burch"}
    taken = handedits.seen(s, db, db.listing(iid, "poshmark"), seen)
    assert taken["found"] == {"title": HERS}
    it = db.item(iid)
    assert loads(it["renders"])["poshmark"]["title"] == HERS          # every relist posts from it
    assert it["owner_title"] == HERS
    text = edits(db, iid, "text")
    assert set(text) == {"depop", "vinted"}
    assert text["vinted"]["title"] == HERS and text["vinted"]["expect_title"] == TITLE    # what Vinted shows now
    assert text["depop"]["first_line"] == HERS and text["depop"]["expect_first_line"] == TITLE
    assert text["depop"]["description"].startswith(f"{HERS}\n")
    assert loads(db.listing(iid, "vinted")["fields_json"])["title"] == HERS
    assert loads(db.listing(iid, "depop")["fields_json"])["description"].split("\n")[0] == HERS
    assert len(said.ops) == 1 and "✍️" in said.ops[0] and "on Poshmark" in said.ops[0]
    assert "Depop, Vinted" in said.ops[0] and "every relist keeps it" in said.ops[0]
    # read again: hers now — nothing more
    assert handedits.seen(s, db, db.listing(iid, "poshmark"), seen) == {}
    assert len(said.ops) == 1


def test_a_site_still_showing_our_old_title_is_no_edit_of_hers(s, db, said):
    iid = live_everywhere(db)
    handedits.seen(s, db, db.listing(iid, "poshmark"), {"title": HERS})
    vinted = db.listing(iid, "vinted")
    assert handedits.differences(s, db, vinted, {"title": TITLE}) == {}          # our edit is under way there
    db.conn.execute("UPDATE listing_edits SET status='failed' WHERE item_id=?", (iid,))
    assert handedits.differences(s, db, vinted, {"title": TITLE}) == {}          # an old value of ours: never hers
    assert handedits.differences(s, db, vinted, {"title": "Tory Burch Bow Flats size 7.5"}) == {
        "title": "Tory Burch Bow Flats size 7.5"}                                 # a new one there is


def test_her_brand_goes_everywhere_but_a_name_of_ours_or_an_empty_brand_is_no_edit(s, db, said):
    iid = live_everywhere(db)
    posh = db.listing(iid, "poshmark")
    assert handedits.differences(s, db, posh, {"brand": "TORY BURCH"}) == {}     # the site's spelling of ours
    assert handedits.differences(s, db, posh, {"brand": ""}) == {}               # a site's fallback, never hers
    # live 2026-11-27: Poshmark's longer name our brand rule picked ("lululemon" → "lululemon athletica") is ours
    assert handedits.differences(s, db, posh, {"brand": "Tory Burch Sport"}) == {}
    taken = handedits.seen(s, db, posh, {"brand": "SKIMS"})
    assert taken["found"] == {"brand": "SKIMS"}
    brand = edits(db, iid, "brand")
    assert set(brand) == {"depop", "vinted"}
    assert brand["vinted"]["fields"]["brand"] == "SKIMS"
    it = db.item(iid)
    assert it["owner_brand"] == "SKIMS" and loads(it["renders"])["poshmark"]["brand"] == "SKIMS"
    assert loads(db.listing(iid, "depop")["fields_json"])["brand"] == "SKIMS"   # its relist posts with it
    assert "brand SKIMS" in said.ops[0]


def test_her_brand_from_vinted_is_looked_up_on_poshmark_first_and_ours_stays_the_next_name(s, db, said):
    """Live 2026-11-27: Vinted's "RALPH Ralph Lauren" (Vinted had no "Lauren Ralph Lauren"), "Polo Sport Ralph
    Lauren" — Poshmark's list may lack them, and a look on its edit page can spend one of its three brand edits."""
    from thrift_agent import brandcheck
    iid = live_everywhere(db)
    taken = handedits.seen(s, db, db.listing(iid, "vinted"), {"title": TITLE, "brand": "Tory Burch Sport"})
    assert taken == {}                                   # a longer form of ours: ours
    taken = handedits.seen(s, db, db.listing(iid, "vinted"), {"brand": "Miller by Tory"})
    assert taken["found"] == {"brand": "Miller by Tory"} and taken["poshmark_brand_looked_up"] is True
    brand = edits(db, iid, "brand")
    assert set(brand) == {"depop"}                       # no blind edit on Poshmark: its look first
    assert brand["depop"]["fields"]["brand_candidates"][:2] == ["Miller by Tory", "Tory Burch"]   # ours next
    assert brandcheck.entries(db)[iid]["brand"] == "Miller by Tory"
    render = loads(db.item(iid)["renders"])["poshmark"]
    assert (render["brand"], render["brand_label"]) == ("Miller by Tory", "Tory Burch")
    assert "looked up in its list first" in said.ops[-1]


def test_her_depop_description_is_the_items_description_on_every_site(s, db, said):
    iid = live_everywhere(db)
    mine = f"{TITLE}\n\nRed suede flats with a little bow.\n\n#toryburch #flats"
    taken = handedits.seen(s, db, db.listing(iid, "depop"), {"description": mine})
    assert taken["found"] == {"description": "Red suede flats with a little bow."}   # its title (first line) is ours
    text = edits(db, iid, "text")
    assert set(text) == {"poshmark", "vinted"}
    assert text["vinted"]["description"] == "Red suede flats with a little bow."
    assert text["vinted"]["expect_description"] == "Red flats."
    assert loads(db.item(iid)["renders"])["poshmark"]["description"] == "Red suede flats with a little bow."
    assert loads(db.listing(iid, "vinted")["fields_json"])["description"] == "Red suede flats with a little bow."
    assert "her description" in said.ops[0] and "on Depop" in said.ops[0]


def test_a_sites_own_way_of_keeping_a_text_is_no_edit(s, db, said):
    iid = live_everywhere(db)
    posh = db.listing(iid, "poshmark")
    assert handedits.differences(s, db, posh, {"description": "Red flats.\n\nBrand: Tory Burch"}) == {}   # WO59
    assert handedits.differences(s, db, posh, {"description": "Red  flats.  \r\n"}) == {}
    assert handedits.differences(s, db, posh, {"title": TITLE.replace(" ", "  ")}) == {}
    assert handedits.differences(s, db, db.listing(iid, "depop"), {"description": DEPOP_TEXT + "\n"}) == {}
    assert said.ops == []


def test_the_rule_switched_off_takes_nothing(s, db, said):
    iid = live_everywhere(db)
    s.data["hand_edits"] = {"enabled": False}
    assert handedits.seen(s, db, db.listing(iid, "poshmark"), {"title": HERS}) == {}
    assert db.item(iid)["owner_title"] is None and said.ops == []


def test_a_relist_that_left_her_listing_for_its_title_goes_ahead_with_her_title(s, db, said):
    iid = live_everywhere(db)
    db.conn.execute("INSERT INTO relist_cycles (item_id, cycle, state, started_at, updated_at) VALUES "
                    "(?, 1, 'running', '2026-11-28T01:00:00+00:00', '2026-11-28T01:00:00+00:00')", (iid,))
    db.conn.execute("INSERT INTO relist_sites (item_id, marketplace, cycle, state, old_url, why, updated_at) VALUES "
                    "(?, 'poshmark', 1, 'left', ?, ?, '2026-11-28T01:00:00+00:00')",
                    (iid, URLS["poshmark"], f"its title there is “{HERS[:60]}”"))
    db.conn.commit()
    taken = handedits.seen(s, db, db.listing(iid, "poshmark"), {"title": HERS})
    assert taken["relist_again"] == ["poshmark"]
    row = db.conn.execute("SELECT state, why FROM relist_sites WHERE item_id=?", (iid,)).fetchone()
    assert (row["state"], row["why"]) == ("due", None)
    assert "Its relist on Poshmark goes ahead with it" in said.ops[0]
    # the look: her title is ours now; a site still showing our old one is ours too
    page = {"title": HERS, "inventory": {"status": "available"}, "active_buyer_offer_count": 0}
    assert rs.posh_look(page, [loads(db.item(iid)["renders"])["poshmark"]["title"], *handedits.titles(db, iid)],
                        None)["ours"] is True
    old = {**page, "title": TITLE}
    assert rs.posh_look(old, [HERS, *handedits.titles(db, iid)], None)["ours"] is True
    assert rs.posh_look({**page, "title": "Another listing"}, [HERS, *handedits.titles(db, iid)], None)["ours"] is False


def test_a_closed_cycle_that_left_her_listing_is_opened_again(s, db, said):
    """Live 2026-11-27: the silk pants' cycle closed at 9:55 PM with Poshmark left for her title."""
    iid = live_everywhere(db)
    db.conn.execute("INSERT INTO relist_cycles (item_id, cycle, state, started_at, done_at, updated_at) VALUES "
                    "(?, 1, 'done', '2026-11-28T01:00:00+00:00', '2026-11-28T02:55:48+00:00', "
                    "'2026-11-28T02:55:48+00:00')", (iid,))
    for mp, state, why in (("poshmark", "left", f"its title there is “{HERS[:60]}”"), ("vinted", "relisted", None),
                           ("ebay", "left", "posted 0 days ago — not a month old: it goes with the next cycle")):
        db.conn.execute("INSERT INTO relist_sites (item_id, marketplace, cycle, state, old_url, why, updated_at) "
                        "VALUES (?, ?, 1, ?, ?, ?, '2026-11-28T01:00:00+00:00')", (iid, mp, state, URLS.get(mp), why))
    db.conn.commit()
    assert handedits.seen(s, db, db.listing(iid, "poshmark"), {"title": HERS})["relist_again"] == ["poshmark"]
    cycle = db.conn.execute("SELECT state, done_at FROM relist_cycles WHERE item_id=?", (iid,)).fetchone()
    assert (cycle["state"], cycle["done_at"]) == ("running", None)
    states = dict(db.conn.execute("SELECT marketplace, state FROM relist_sites WHERE item_id=?", (iid,)).fetchall())
    assert states == {"poshmark": "due", "vinted": "relisted", "ebay": "left"}       # only the one left for her title


def test_the_scan_lists_her_edits_and_changes_nothing(s, db, said):
    iid = live_everywhere(db)
    shops = s.path("db").parent / "shops"
    shops.mkdir(parents=True, exist_ok=True)
    (shops / "vinted.json").write_text(json.dumps({"listings": [{"id": "5567788990", "title": TITLE, "brand": "SKIMS"}]}),
                                       encoding="utf-8")
    db.upsert_listing(iid, "vinted", listing_id="5567788990")
    found = handedits.scan(s, db, read_posh=lambda url: {"for_sale": True, "title": HERS, "description": "Red flats.",
                                                         "brand": "Tory Burch"})
    assert sorted((d["site"], d["found"]) for d in found) == [("poshmark", {"title": HERS}),
                                                               ("vinted", {"brand": "SKIMS"})]
    assert db.item(iid)["owner_title"] is None and edits(db, iid) == {} and said.ops == []


def test_her_title_corrected_by_thrift_text_is_the_items_own_and_every_site_gets_it(s, db, said, monkeypatch):
    """Alex, 2026-11-27: her typo "lLauren" fixed everywhere — the site she wrote it on too — and the rest of her
    title as she wrote it. `thrift text <item> --title …` queues the edits (each carrying what its site shows now),
    then the corrected title is the item's own; a site still showing her typo until its edit lands is no new edit."""
    from typer.testing import CliRunner

    from thrift_agent import cli
    typo = "Lauren Ralph lLauren Striped Dress Shirt Classic Fit Cotton size L"
    fixed = "Lauren Ralph Lauren Striped Dress Shirt Classic Fit Cotton size L"
    iid = live_everywhere(db)
    handedits.seen(s, db, db.listing(iid, "vinted"), {"title": typo})            # hers, on Vinted
    db.conn.execute("UPDATE listing_edits SET status='done'")                     # her title landed on the others
    monkeypatch.setattr(cli, "_db", lambda: db)
    got = CliRunner().invoke(cli.app, ["text", iid, "--title", fixed])
    assert got.exit_code == 0, got.output
    text = {mp: p for mp, p in edits(db, iid, "text").items()}
    pending = {r["marketplace"]: json.loads(r["payload"]) for r in db.conn.execute(
        "SELECT * FROM listing_edits WHERE item_id=? AND status='pending'", (iid,))}
    assert set(pending) == {"poshmark", "depop", "vinted"} and pending["vinted"]["expect_title"] == typo
    assert pending["vinted"]["title"] == fixed and pending["depop"]["first_line"] == fixed
    assert text
    it = db.item(iid)
    assert it["owner_title"] == fixed and loads(it["renders"])["poshmark"]["title"] == fixed
    assert loads(db.listing(iid, "vinted")["fields_json"])["title"] == fixed
    assert loads(db.listing(iid, "depop")["fields_json"])["description"].splitlines()[0] == fixed
    ledger = loads(it["hand_edits"])["title"]
    assert ledger["value"] == fixed and typo in ledger["was"]
    db.conn.execute("UPDATE listing_edits SET status='done'")
    assert handedits.seen(s, db, db.listing(iid, "vinted"), {"title": typo}) == {}   # not landed yet: never hers
    assert handedits.seen(s, db, db.listing(iid, "vinted"), {"title": fixed}) == {}
