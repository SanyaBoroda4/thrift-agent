"""WO74 7c (the owner, 2026-12-11: "remove 'Belle-inspired' and add the Disney princess names to the trademark guard").

Live: i_261101_148e26, an unlicensed Relibeauty costume, up as "Relibeauty Belle Princess Costume Dress with Tiara, Yellow
Gold size 11" with "Belle-inspired princess costume dress in yellow gold …" — a Disney character on an unlicensed item;
Poshmark's counterfeit rules treat "<mark>-inspired" as a red flag. The guard (brands.py, data/trademarks.json
"characters") now takes a princess name off a title, a description or a hashtag where it IS the character — and only
there: belle, jasmine, aurora, anna, snow white are ordinary words, colours, scents and brands too. What is live already
is put right by ONE text edit per live site (thrift_agent/markfix.py, `thrift marks`), never over her own words."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from thrift_agent import brands, cli, edits, pipeline
from thrift_agent.config import Settings
from thrift_agent.db import DB, loads
from thrift_agent.schema import CopyOut

TITLE = "Relibeauty Belle Princess Costume Dress with Tiara, Yellow Gold size 11"
DESC = ("Belle-inspired princess costume dress in yellow gold with a sheer glitter overlay and rose print on the skirt. "
        "Off-the-shoulder pleated neckline with a rhinestone brooch accent, long sheer sleeves, and a flattering peplum "
        "waist. Includes the matching tiara and gloves for a complete dress-up set.\nMaterial: 95% polyester, 5% spandex."
        "\nGently pre-loved, please see photos for condition.\nSize 10/11 (fits 10–11).")
NEW_TITLE = "Relibeauty Princess Costume Dress with Tiara, Yellow Gold size 11"
NEW_DESC = DESC.replace("Belle-inspired princess costume dress", "Princess costume dress")
OWN = brands.own_names("Relibeauty", "Relibeauty")


# ---------------------------------------------------------------- the guard

def test_belle_leaves_the_live_costumes_title_and_description():
    assert brands.guard(TITLE, OWN) == (NEW_TITLE, ["Belle"])
    assert brands.guard(DESC, OWN) == (NEW_DESC, ["Belle"])            # "-inspired" with it, the sentence capitalised
    depop = f"{TITLE}\n\n{DESC}\n\n#relibeauty #belle #theater"
    assert brands.guard(depop, OWN) == (f"{NEW_TITLE}\n\n{NEW_DESC}\n\n#relibeauty #theater", ["Belle"])


@pytest.mark.parametrize("text, gone", [
    ("Princess Jasmine Costume Girls 5T", ["Jasmine"]),
    ("Kids Ariel Mermaid Costume Dress-Up size 6", ["Ariel"]),
    ("Girls Elsa Frozen Nightgown size 6", ["Elsa", "Frozen"]),                    # a film is the character's cue
    ("Cinderella Blue Ball Gown Costume, size 4", ["Cinderella"]),
    ("Snow White Cosplay Dress Adult M", ["Snow White"]),
    ("Sleeping Beauty Aurora Pink Gown, Disney Princess Dress-Up", ["Disney Princess", "Aurora", "Sleeping Beauty"]),
    ("Moana costume with lei", ["Moana"]),
])
def test_a_princess_name_goes_where_it_is_the_character(text, gone):
    out, found = brands.guard(text, OWN)
    assert sorted(found) == sorted(gone)
    for name in gone:
        assert name.lower() not in out.lower()


@pytest.mark.parametrize("brand, text", [
    ("Jo Malone", "Jo Malone Jasmine Green Tea Scented Candle"),               # a scent
    ("Anna Sui", "Anna Sui Floral Costume Jewelry Necklace"),                    # her brand; costume jewelry
    ("Zara", "Zara Anna Sui-Style Dress"),                                       # no cue
    ("Anthropologie", "Snow White Lace Blouse with princess seams"),            # a colour; a garment term
    ("Vintage", "Aurora Borealis Crystal Costume Jewelry Brooch"),               # AB crystals
    ("Free People", "Free People Belle Ruffle Top. Easy to dress up or down."),   # the verb, never the cue
    ("Tiffany & Co", "Tiffany & Co Elsa Peretti Open Heart Pendant"),            # a designer
    ("Princess Polly", "Princess Polly Ariel Mini Dress, size 4"),               # her brand's word is no cue
    ("J. Crew", "J. Crew Belle Sleeve Top, Snow White, size S"),                 # no cue
])
def test_never_the_ordinary_word_the_colour_the_scent_or_the_brand(brand, text):
    assert brands.guard(text, brands.own_names(brand)) == (text, [])


def test_a_licensed_disney_item_keeps_its_princess():
    disney = brands.own_names("Disney")
    assert brands.guard("Disney Store Belle Princess Costume Girls 7/8", disney)[1] == []
    loungefly = brands.own_names("Loungefly")                                    # its label shows the collab
    assert "Belle" not in brands.guard("Loungefly Belle Mini Backpack Princess", loungefly, ok_text="Disney")[1]
    styled = brands.own_names("Princess Polly")                                  # a style name its label prints
    assert brands.guard("Ariel Princess Mini Dress", styled, ok_text="Ariel")[1] == []


@pytest.mark.parametrize("text, out", [
    ("Disney-inspired princess dress.", "Princess dress."),
    ("A Disney inspired princess dress.", "A princess dress."),
    ("A Disney–inspired princess dress.", "A princess dress."),            # an en dash
    ("A princess dress inspired by Disney’s Belle.", "A princess dress."),  # a curly possessive
    ("Gold sequins. Belle’s yellow ballgown, a princess costume.", "Gold sequins. Yellow ballgown, a princess "
                                                                         "costume."),
    ("Belle-themed princess costume", "Princess costume"),
])
def test_an_inspired_phrase_goes_whole_however_it_is_written(text, out):
    got, found = brands.guard(text, OWN)
    assert got == out and found
    assert "inspired" not in got.lower() and "themed" not in got.lower()


def test_a_hashtag_is_read_in_the_titles_context():
    assert brands.foreign_marks("belle", OWN, context=TITLE) == ["Belle"]
    assert brands.foreign_marks("jasmine", brands.own_names("Jo Malone"), context="Jo Malone Jasmine Candle") == []
    copy = CopyOut(poshmark_title=TITLE, poshmark_description=DESC, depop_description=f"{TITLE}\n\n{DESC}",
                   depop_hashtags=["relibeauty", "belle", "princess", "costume", "yellow"])
    facts = SimpleNamespace(brand=SimpleNamespace(value="Relibeauty"), style_name=None, premium=None)
    out, removed = pipeline.guard_marks(copy, facts, "Relibeauty", None)
    assert out.poshmark_title == NEW_TITLE and out.poshmark_description == NEW_DESC
    assert out.depop_hashtags == ["relibeauty", "princess", "costume", "yellow"] and "Belle" in removed


# ---------------------------------------------------------------- the live listings: one text edit per live site

def _settings(tmp_path) -> Settings:
    paths = {k: str(tmp_path / k) for k in ("inbox", "work", "archive", "failed", "chrome_profile", "control")}
    s = Settings({"machine_role": "prod", "paths": {**paths, "db": str(tmp_path / "state.db")}, "models": {}})
    s.ensure_dirs()
    return s


def costume(db: DB, posh_status: str = "delisted", **item) -> str:
    """The live costume as the snapshot holds it: Depop, Vinted and eBay live; Poshmark hidden by the restriction."""
    bid = db.add_batch("share_belle", 5)
    db.set_batch(bid, status="split")
    iid = db.add_item(bid, 1, "work/1")
    facts = {"brand": {"value": "Relibeauty", "source": "photo", "confidence": 0.95},
             "style_name": {"value": None}, "premium": {"collab": {"value": None}, "line": {"value": None}}}
    db.set_item(iid, status="posted", facts=facts,
                renders={"poshmark": {"title": TITLE, "description": DESC, "brand": "Relibeauty"}}, **item)
    db.upsert_listing(iid, "poshmark", status=posh_status, url="https://poshmark.com/listing/x-6b0f51d5a63616de7a36e22d",
                      fields_json={"guesses": [], "checks": []})
    db.upsert_listing(iid, "depop", status="posted", url="https://www.depop.com/products/shop-relibeauty-belle-545c/",
                      fields_json={"description": f"{TITLE}\n\n{DESC}\n\n#relibeauty #theater #yellow",
                                   "brand": "Relibeauty"})
    for site, url in (("vinted", "https://www.vinted.com/items/11052983887"),
                      ("ebay", "https://www.ebay.com/itm/407358641790")):
        db.upsert_listing(iid, site, status="posted", url=url, fields_json={"title": TITLE, "description": DESC})
    return iid


def queued(db: DB) -> dict[str, dict]:
    return {r["marketplace"]: json.loads(r["payload"]) for r in
            db.conn.execute("SELECT * FROM listing_edits WHERE kind='text' AND status='pending'")}


def test_the_live_costume_gets_one_text_edit_per_live_site(tmp_path):
    from thrift_agent import markfix
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    iid = costume(db)
    plan = markfix.plan(s, db)
    assert [(e["item"], e["site"], e["marks"]) for e in plan] == [(iid, "depop", ["Belle"]), (iid, "vinted", ["Belle"]),
                                                                 (iid, "ebay", ["Belle"])]   # Poshmark: hidden now
    assert queued(db) == {}                                                      # a plan changes nothing
    made = markfix.apply(s, db)
    rows = queued(db)
    assert set(rows) == {"depop", "vinted", "ebay"} and all(e["rows"] for e in made)
    assert rows["vinted"] == {"expect_title": TITLE, "title": NEW_TITLE, "description": NEW_DESC,
                              "expect_description": DESC}                        # what the site shows now: hers left
    assert rows["ebay"]["title"] == NEW_TITLE and rows["ebay"]["description"] == NEW_DESC
    assert rows["depop"]["first_line"] == NEW_TITLE and rows["depop"]["expect_first_line"] == TITLE
    assert rows["depop"]["description"] == f"{NEW_TITLE}\n\n{NEW_DESC}\n\n#relibeauty #theater #yellow"
    assert markfix.apply(s, db) and len(queued(db)) == 3                         # never a second edit in flight
    # the day Poshmark lifts it: `thrift posh-restore --apply` puts its row back — then its edit too
    db.upsert_listing(iid, "poshmark", status="posted")
    again = markfix.apply(s, db)
    assert [e["site"] for e in again if e["rows"]] == ["poshmark"]
    assert queued(db)["poshmark"]["title"] == NEW_TITLE and queued(db)["poshmark"]["expect_title"] == TITLE


def test_the_records_follow_when_the_edit_lands(tmp_path):
    from thrift_agent import markfix
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    iid = costume(db, posh_status="posted")
    markfix.apply(s, db)
    for site, payload in queued(db).items():
        edits._mirror(db, iid, site, payload)                                    # each edit saved and read back
    assert markfix.plan(s, db) == []                                             # nothing left to put right
    posh = loads(db.item(iid)["renders"])["poshmark"]
    assert posh["title"] == NEW_TITLE and posh["description"] == NEW_DESC       # every relist posts from it


def test_never_her_own_title_nor_her_own_description(tmp_path):
    from thrift_agent import markfix
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    ledger = {"description": {"value": DESC, "site": "depop", "at": "2026-11-28T10:00:00+00:00", "was": []}}
    costume(db, owner_title=TITLE, hand_edits=ledger)                            # her title, her description
    assert markfix.plan(s, db) == []
    db2 = DB(tmp_path / "other.db")
    costume(db2, owner_title=TITLE)                                              # her title only: the description goes
    entries = markfix.plan(s, db2)
    assert entries and all(e["title"] is None and e["description"] for e in entries)
    depop = next(e for e in entries if e["site"] == "depop")
    assert depop["description"][1].startswith(f"{TITLE}\n\nPrincess costume dress")


def test_thrift_marks_scans_and_applies(tmp_path, monkeypatch):
    s = _settings(tmp_path)
    db = DB(s.path("db"))
    costume(db)
    monkeypatch.setattr(cli, "settings", lambda: s)
    monkeypatch.setattr(cli, "_db", lambda: db)
    r = CliRunner().invoke(cli.app, ["marks", "--scan"])
    assert r.exit_code == 0, r.output
    assert "3 listings to put right (nothing changed)" in r.output and queued(db) == {}
    r = CliRunner().invoke(cli.app, ["marks", "--apply"])
    assert r.exit_code == 0, r.output
    assert "3 edit(s) queued" in r.output and len(queued(db)) == 3
    assert CliRunner().invoke(cli.app, ["marks"]).exit_code != 0                 # one of --scan, --apply
