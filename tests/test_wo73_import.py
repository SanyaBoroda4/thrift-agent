"""WO73 — her own Poshmark listings, made before the agent, go up on Depop, Vinted and eBay and are the agent's from
then on (thrift_agent/imports.py). Everything here runs on stand-ins: Poshmark's public pages are made-up HTML with a
page state, the photos are generated pictures, and nothing reaches a real site."""
import io
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from PIL import Image
from test_crosslist_flow import _settings

from thrift_agent import approve, crosslist, handedits, imports, notify, pricedrop
from thrift_agent import relistcycle as rc
from thrift_agent.db import DB, loads

NOW = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)            # Tue Dec 1, 3:00 PM in New York
SHE = "6a1b2c3d4e5f60718293a4b5"


def iso(t):
    return t.isoformat(timespec="seconds")


def picture(seed: int, size=(64, 64)) -> bytes:
    """A photo of its own: a pattern no other seed draws (so its perceptual hash is its own)."""
    import random
    rnd = random.Random(seed)
    im = Image.new("RGB", size)
    px = im.load()
    for x in range(size[0]):
        for y in range(size[1]):
            v = rnd.randint(0, 255) if (x // 8 + y // 8 + seed) % 2 else 255 - rnd.randint(0, 60)
            px[x, y] = (v, (v * 3 + seed) % 256, (v * 7) % 256)
    buf = io.BytesIO()
    im.resize((256, 256)).save(buf, "JPEG")
    return buf.getvalue()


def listing(lid: str, title: str, price=40, status="available", n_photos=3, seed=1, **more) -> dict:
    return {"id": lid, "title": title, "description": more.pop("description", "Lovely top."),
            "brand": more.pop("brand", "Zara"), "price_amount": {"val": str(price)},
            "original_price_amount": {"val": str(more.pop("original", 0))},
            "department": {"display": more.pop("department", "Women")},
            "category_v2": {"display": more.pop("category", "Tops")},
            "category_features": [{"display": more.pop("subcategory", "Blouses")}],
            "size": more.pop("size", "M"), "condition": more.pop("condition", "uln"),
            "colors": [{"name": "White"}], "like_count": more.pop("likes", 3),
            "created_at": more.pop("created", "2026-05-02T10:00:00-07:00"),
            "inventory": {"status": status}, "status": "published",
            "cover_shot": {"id": f"{lid}-c", "url_large": f"https://cdn/{lid}/l_{seed}c.jpg"},
            "pictures": [{"id": f"{lid}-{n}", "url_large": f"https://cdn/{lid}/l_{seed}p{n}.jpg"}
                         for n in range(n_photos - 1)], **more}


def page(state: dict) -> str:
    return f"<html><script>window.__INITIAL_STATE__ = {json.dumps(state)};</script></html>"


class Posh:
    """Her closet's public pages, `per` listings a page, and each listing's own page."""

    def __init__(self, listings: list[dict], per: int = 2):
        self.listings, self.per, self.asked = listings, per, []

    def __call__(self, url: str):
        self.asked.append(url)
        if "/closet/" in url:
            start = int(url.split("max_id=")[1]) if "max_id=" in url else 0
            data = [x for x in self.listings if x["inventory"]["status"] == "available"]
            chunk = data[start:start + self.per]
            more = {"total": len(data)}
            if start + self.per < len(data):
                more["next_max_id"] = str(start + self.per)
            return 200, page({"$_closet": {"listingsPostData": {"data": chunk, "more": more}}}), url
        lid = url.rstrip("/").rsplit("/", 1)[-1]
        d = next((x for x in self.listings if x["id"] == lid), None)
        if d is None:
            return 404, "", url
        return 200, page({"$_listing_details": {"listingDetails": d}}), f"https://poshmark.com/listing/x-{lid}"


def fetcher(extra: dict | None = None):
    """Each photo address answers its own picture (the seed in its name); the originals (no l_ prefix) don't."""
    def fetch(url: str):
        if extra and url in extra:
            return extra[url]
        name = url.rsplit("/", 1)[-1]
        if not name.startswith("l_"):
            return None
        return picture(sum(ord(c) for c in name))
    return fetch


@pytest.fixture
def said(monkeypatch):
    out = SimpleNamespace(group=[], ops=[])
    monkeypatch.setattr(notify, "group", out.group.append)
    monkeypatch.setattr(notify, "say", out.ops.append)
    return out


@pytest.fixture
def s(tmp_path):
    s = _settings(tmp_path)
    s.data["marketplaces"]["poshmark"]["username"] = "hercloset"
    s.data["imports"] = {"enabled": True, "per_day": 12}
    return s


@pytest.fixture
def db(s):
    return DB(s.path("db"))


def made(s, db, *recs, fetch=None) -> list[str]:
    """Her listings read and made into items, as the inventory makes them (no sleep between pages)."""
    got = imports.inventory(s, db, get=Posh(list(recs)), pace=0)
    assert got["read"], got
    return imports.make_items(s, db, fetch or fetcher())


def processed(s, db, iid, title="Zara Satin Blouse White size M", description="White satin blouse.") -> None:
    """The worker's processing as it ends for an import (the copy written, the status the import's)."""
    db.set_item(iid, renders={"poshmark": {"title": title, "description": description, "price": 40, "brand": "Zara",
                                           "photos": ["01.jpg"]}},
                facts={"condition": "like_new"}, gate={"decision": "publish", "reasons": []},
                status=imports.status_for(db, iid))
    imports.processed(s, db, iid)


# ---------------------------------------------------------------- 1. the inventory

def test_her_closet_read_to_its_end_every_available_listing_not_ours(s, db):
    ours = "aa" * 12
    mine = [listing(f"{n:024x}", f"Her top {n}") for n in range(1, 6)]
    gone = [listing("bb" * 12, "Sold one", status="sold_out"), listing("cc" * 12, "Not for sale",
                                                                       status="not_for_sale")]
    theirs = Posh([listing(ours, "Our own"), *mine, *gone], per=2)
    db.upsert_listing(db.add_item(db.add_batch("x", 1), 1, "w"), "poshmark", status="posted",
                      url=f"https://poshmark.com/listing/Our-own-{ours}", listing_id=ours)
    got = imports.inventory(s, db, get=theirs, pace=0)
    assert got == {"read": True, "total": 6, "pages": 3, "ours": 1, "hers": 5}
    assert [r["listing_id"] for r in imports.rows(db)] == [x["id"] for x in mine]
    assert sum("max_id=" in u for u in theirs.asked) == 2          # Poshmark's own paging, page 2 and 3
    assert {r["state"] for r in imports.rows(db)} == {imports.FOUND}


def test_a_closet_not_read_to_its_end_records_nothing(s, db):
    def short(url):
        if "max_id" in url:
            return 500, "", url
        return 200, page({"$_closet": {"listingsPostData": {"data": [listing("dd" * 12, "One")],
                                                            "more": {"total": 9, "next_max_id": "1"}}}}), url
    got = imports.inventory(s, db, get=short, pace=0)
    assert not got["read"] and imports.rows(db) == []


def test_a_listing_reserved_or_sold_on_its_own_page_is_left_out(s, db):
    one = listing("ee" * 12, "Reserved top")
    posh = Posh([one])
    seen = posh.__call__

    def get(url):                                                      # the closet shows it, its own page says reserved
        status, text, final = seen(url)
        if "/listing/" in url:
            return 200, page({"$_listing_details": {"listingDetails": {**one, "inventory": {"status": "reserved"}}}}), final
        return status, text, final
    assert imports.inventory(s, db, get=get, pace=0)["hers"] == 0


def test_each_one_becomes_an_item_with_her_price_photos_and_poshmark_listing(s, db):
    [iid] = made(s, db, listing(SHE, "Zara satin blouse", price=40, n_photos=4, size="M", condition="nwt"))
    it = db.item(iid)
    assert it["import_of"] == SHE and it["status"] == "new" and it["owner_price"] == 40
    assert it["owner_brand"] == "Zara" and it["owner_size"] == "M" and it["owner_condition"] == "NWT"
    assert loads(it["owner_category"]) == {"department": "Women", "category": "Tops", "subcategory": "Blouses"}
    photos = sorted((s.path("work") / f"import_{SHE}" / "item_01" / "photos").glob("*.jpg"))
    assert [p.name for p in photos] == ["01.jpg", "02.jpg", "03.jpg", "04.jpg"]       # her cover first, her order
    posh = db.listing(iid, "poshmark")
    assert posh["status"] == "posted" and posh["listing_id"] == SHE and posh["price"] == 40
    assert posh["posted_at"].startswith("2026-05-02")                  # the day SHE listed it
    assert "Her own Poshmark listing" in it["note"] and "Zara satin blouse" in it["note"]
    ledger = loads(it["hand_edits"])                                   # her text: earlier values of ours
    assert ledger["title"]["was"] == ["Zara satin blouse"] and "value" not in ledger["title"]


def test_no_size_on_her_listing_is_decided_never_skipped(s, db, monkeypatch):
    from thrift_agent import pipeline
    [iid] = made(s, db, listing(SHE, "Zara scarf", size=""))
    assert db.item(iid)["owner_size"] is None
    asked = []
    monkeypatch.setattr(pipeline, "settle_size", lambda s_, db_, i: asked.append(i) or "OS")
    processed(s, db, iid)
    assert asked == [iid]
    assert any("listed as OS" in n for n in imports.data_of(imports.row_of_item(db, iid))["notes"])


def test_fair_on_her_listing_is_good_never_fair(s, db):
    [iid] = made(s, db, listing(SHE, "Zara top", condition="uf"))
    assert db.item(iid)["owner_condition"] == "good"


def test_every_condition_of_hers_is_one_the_schema_and_the_prices_know():
    """Live 2026-11-30 12:53 AM: her NWT imports carried Poshmark's own code "nwt" and failed the price step
    (KeyError 'nwt' in condition_multiplier) — every code maps onto our Condition names."""
    from typing import get_args

    import yaml

    from thrift_agent.schema import Condition
    from thrift_agent.brain.price import price  # noqa: F401 — the step that failed
    multipliers = yaml.safe_load(open("config/settings.yaml", encoding="utf-8"))["pricing"]["condition_multiplier"]
    for code, cond in imports.CONDITION.items():
        assert cond in get_args(Condition) and cond in multipliers, (code, cond)


def test_an_empty_brand_field_is_no_no_brand_of_hers(s, db):
    """Live 2026-11-30: "Kendall + Kylie Striped Swimsuit Set" — the brand in her title, her brand field empty — went
    "no brand" everywhere. An empty field leaves the brand to the brand rule (her title is in the seller note); what
    it decided is named in the plan; the first install's "none" is taken back and the item written again."""
    [iid] = made(s, db, listing(SHE, "Kendall + Kylie Striped Swimsuit Set Size: S", brand=""))
    it = db.item(iid)
    assert it["owner_brand"] is None and "Kendall + Kylie" in it["note"]
    db.set_item(iid, renders={"poshmark": {"title": "Kendall + Kylie Striped Bikini Set size S",
                                           "description": "Striped bikini."}},
                facts={"brand": {"value": "Kendall + Kylie", "source": "note", "confidence": 0.9}},
                status=imports.status_for(db, iid))
    imports.processed(s, db, iid)
    notes = imports.data_of(imports.row_of_item(db, iid))["notes"]
    assert any("no brand on her listing — listed as “Kendall + Kylie”" in n for n in notes)
    db.set_item(iid, owner_brand="none")                                  # as the first install made it
    assert imports.repair(db) == [iid]
    it = db.item(iid)
    assert it["owner_brand"] is None and it["status"] == "new"            # written again, her title's brand read
    db.set_item(iid, owner_brand="none")
    imports._set(db, imports.row_of_item(db, iid)["listing_id"], state=imports.QUEUED)
    assert imports.repair(db) == []                                       # let in already: never changed


def test_her_fields_are_answers_only_when_real_ones():
    """Live 2026-11-30, her own fields as the first install took them: "size OS" on hats and a bag (the agent's own
    titles never carry one), "size Various", "size 37" for sandals she titled "size 7" (titles are US only),
    "Rhythm.. Plaid" from her brand "Rhythm.", and "New with Tags" for a tunic "worn twice"."""
    a = imports.her_answers
    assert a({"size": "OS"})["owner_size"] is None and a({"size": "One Size"})["owner_size"] is None
    assert a({"size": "Various"})["owner_size"] is None and a({"size": "M/L"})["owner_size"] == "M/L"
    assert a({"size": "37", "department": "Women", "category": "Shoes"})["owner_size"] is None
    assert a({"size": "7.5", "department": "Women", "category": "Shoes"})["owner_size"] == "7.5"
    assert a({"size": "28", "department": "Women", "category": "Jeans"})["owner_size"] == "28"
    assert a({"brand": "Rhythm."})["owner_brand"] == "Rhythm" and a({"brand": "J.Crew"})["owner_brand"] == "J.Crew"
    assert a({"brand": "Smith & Co."})["owner_brand"] == "Smith & Co." and a({"brand": ""})["owner_brand"] is None
    worn = {"condition": "nwt", "title": "Like new tunic/dress Free people size XS-S",
            "description": "Like new, worn twice\nI was wearing like dress but it’s a bit short"}
    assert a(worn)["owner_condition"] == "like_new"
    for still_new in ("New, just tried on", "New, never worn", "Can be worn with jeans or a skirt.", "New with tags"):
        assert a({"condition": "nwt", "description": still_new})["owner_condition"] == "NWT", still_new
    assert a({"condition": "uln", "description": "I wore it twice"})["owner_condition"] == "like_new"
    # the seller note never tells the model a size that isn't one (live: "Size: OS" read back as "size OS")
    assert "Size:" not in imports.note_of({"title": "Michael Kors purse NEW", "size": "OS"})
    assert "Size: M" in imports.note_of({"title": "Zara top", "size": "M"})


def test_the_plan_names_her_size_and_condition_fields_it_did_not_take(s, db, monkeypatch):
    from thrift_agent import pipeline
    monkeypatch.setattr(pipeline, "settle_size", lambda *a, **k: "7")
    [iid] = made(s, db, listing(SHE, "Elegant Black Sandals Jcrew size 7", department="Women", category="Shoes",
                                subcategory="Sandals", size="37", condition="nwt", description="Worn once, lovely."))
    it = db.item(iid)
    assert it["owner_size"] is None and it["owner_condition"] == "like_new"
    processed(s, db, iid)
    notes = imports.data_of(imports.row_of_item(db, iid))["notes"]
    assert any("her size field says “37”" in n and "listed as 7" in n for n in notes), notes
    assert any("New With Tags but her text says “Worn once”" in n for n in notes), notes


def test_the_first_installs_items_are_repaired_once_never_a_later_correction(s, db):
    [iid] = made(s, db, listing(SHE, "Gigi Pip hat", size="OS", brand="Rhythm.", condition="nwt"))
    db.set_item(iid, owner_size="OS", owner_brand="Rhythm.", owner_condition="nwt", status=imports.STATUS)
    assert imports.repair(db) == [iid]
    it = db.item(iid)
    assert (it["owner_size"], it["owner_brand"], it["owner_condition"], it["status"]) == (None, "Rhythm", "NWT", "new")
    db.set_item(iid, owner_brand="Rhythm Label")                          # a later correction (thrift edit)
    assert imports.repair(db) == [] and db.item(iid)["owner_brand"] == "Rhythm Label"


def test_an_import_whose_title_lost_its_brand_is_written_again(s, db):
    [iid] = made(s, db, listing(SHE, "LSpace Blush Pink Textured Striped Top size Small", brand="l*space"))
    db.set_item(iid, status=imports.STATUS, gate={"decision": "publish", "reasons": ["brand missing from title"]})
    assert imports.repair(db) == [iid] and db.item(iid)["status"] == "new"


def test_the_plan_fits_telegrams_limit_whatever_its_length():
    blocks = ["head", "Duplicates:\n" + "\n".join(f"• item {n} — already on Vinted by her {'x' * 180}"
                                                   for n in range(40)), "tail"]
    msgs = imports.pack(blocks)
    assert len(msgs) > 1 and all(len(m) <= imports.MESSAGE_MAX for m in msgs)
    assert "\n".join(msgs).count("• item") == 40 and msgs[0].startswith("head")
    assert imports.pack(["x" * 9000])[0] == "x" * imports.MESSAGE_MAX


def test_an_import_made_with_poshmarks_code_is_repaired_and_processed_again(s, db):
    [iid] = made(s, db, listing(SHE, "Zara blouse", condition="nwt"))
    db.set_item(iid, owner_condition="nwt", status="failed")             # as the first install made it
    assert imports.repair(db) == [iid]
    it = db.item(iid)
    assert it["owner_condition"] == "NWT" and it["status"] == "new"
    assert imports.repair(db) == []                                       # idempotent


# ---------------------------------------------------------------- her facts kept, none invented

HER = ("Gorgeous blouse for spring!\nMeasurements: pit to pit 19\", length 25\".\nSmall stain on the left cuff, "
       "see last photo.\n100% silk.\nNever worn.\nOriginal price $198.\nBundle 2+ items for 15% off!\n#zara #silk")


def test_her_lines_are_her_facts_word_for_word():
    kinds = dict((line, kind) for kind, line in imports.her_lines(HER))
    assert kinds == {"Measurements: pit to pit 19\", length 25\".": "measurement",
                     "Small stain on the left cuff, see last photo.": "flaw", "100% silk.": "material",
                     "Never worn.": "new", "Original price $198.": "retail",
                     "Bundle 2+ items for 15% off!": "bundle"}


def test_her_measurements_and_flaw_stay_in_the_agents_text(s, db):
    [iid] = made(s, db, listing(SHE, "Zara silk blouse", description=HER))
    processed(s, db, iid, description="White silk blouse with a relaxed fit.\nMaterial: 100% silk.")
    text = loads(db.item(iid)["renders"])["poshmark"]["description"]
    for line in ("pit to pit 19\", length 25\"", "Small stain on the left cuff", "Never worn.", "Original price $198.",
                 "Bundle 2+ items"):
        assert line in text
    assert text.count("100% silk") == 1                               # said already: not added twice
    assert text.startswith("White silk blouse with a relaxed fit.")


def test_nothing_is_added_that_neither_her_text_nor_the_photos_show(s, db):
    [iid] = made(s, db, listing(SHE, "Zara blouse", description="Cute blouse, fits true to size."))
    processed(s, db, iid, description="White blouse.")
    assert loads(db.item(iid)["renders"])["poshmark"]["description"] == "White blouse."
    assert imports.keep_her_facts("White blouse.", []) == ("White blouse.", [])


def test_a_closing_brand_line_stays_last():
    text, added = imports.keep_her_facts("Blouse.\nBrand: Mango", [("measurement", "Length 25\".")])
    assert text == "Blouse.\n\nLength 25\".\nBrand: Mango" and added == ["Length 25\"."]


# ---------------------------------------------------------------- 2. duplicates

def elsewhere_with(url, title, cover=None):
    return {"vinted": [{"url": url, "title": title, "text": title, "cover": cover, "price": "35.00"}],
            "depop": [], "ebay": []}


def test_an_import_already_on_vinted_by_her_hand_is_adopted_never_listed_twice(s, db, said, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara satin blouse white", n_photos=2))
    cover = fetcher()(f"https://cdn/{SHE}/l_1c.jpg")                    # her very photo, on Vinted
    found = imports.find_duplicates(s, db, elsewhere_with("https://www.vinted.com/items/111", "Zara blouse",
                                                          "https://v/cover.jpg"), fetch=fetcher({"https://v/cover.jpg":
                                                                                                 cover}))
    assert found[SHE]["vinted"]["verdict"] == "sure"
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    assert imports.let_in(s, db, NOW) == [iid]
    v = db.listing(iid, "vinted")
    assert v["status"] == "posted" and v["url"] == "https://www.vinted.com/items/111" and v["listing_id"] == "111"
    assert db.listing(iid, "depop")["status"] == "queued"
    assert imports.targets(s, db, imports.row_of_item(db, iid)) == ["depop"]
    texts = {r["marketplace"]: loads(r["payload"]) for r in db.conn.execute("SELECT * FROM listing_edits")}
    assert texts["vinted"]["expect_title"] == "Zara blouse"            # her Vinted listing gets the agent's text too


def test_a_doubtful_duplicate_is_not_posted_on_that_site_and_named_in_the_plan(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara satin blouse white size M", brand="Zara", size="M", price=40))
    imports.find_duplicates(s, db, elsewhere_with("https://www.vinted.com/items/222", "Zara satin blouse white size M"),
                            fetch=fetcher())                           # the title alone, no photo to prove it
    row = imports.row_of_item(db, iid)
    assert imports.dups_of(row)["vinted"]["verdict"] == "doubt"
    assert "not posted there" in imports.left_out(row, "vinted")
    processed(s, db, iid)
    text = "\n".join(imports.plan_messages(s, db, NOW))           # the plan, before "go"
    assert "not posted there" in text and "items/222" in text
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    assert db.listing(iid, "vinted") is None and db.listing(iid, "depop")["status"] == "queued"


def test_a_sure_duplicate_on_ebay_is_left_out_there_and_said(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted", "ebay"])
    [iid] = made(s, db, listing(SHE, "Zara satin blouse", n_photos=2))
    cover = fetcher()(f"https://cdn/{SHE}/l_1c.jpg")
    imports.find_duplicates(s, db, {"ebay": [{"url": "https://www.ebay.com/itm/123456789012", "title": "Blouse",
                                              "cover": "https://e/c.jpg"}]}, fetch=fetcher({"https://e/c.jpg": cover}))
    row = imports.row_of_item(db, iid)
    assert "isn't the agent's" in imports.left_out(row, "ebay") and "ebay" not in imports.targets(s, db, row)


def test_vinted_shop_records_without_an_address_are_compared_and_adopted(s, db, monkeypatch):
    """Live 2026-11-30 12:56 AM: Vinted's wardrobe records carry an id and no address — all 207 were dropped before
    the comparison and her Vinted listings were never checked. The address is built from the id (as our rows hold
    it); her hidden listing is never adopted (a doubt: not posted there); a draft and one of ours aren't hers."""
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    other = "7" * 24
    made(s, db, listing(SHE, "Zara satin blouse white", n_photos=2),
         listing(other, "Levi's 501 jeans", seed=5, n_photos=2, brand="Levi's"))
    iid, iid2 = (imports.rows(db)[n]["item_id"] for n in (0, 1))
    if imports.rows(db)[0]["listing_id"] != SHE:
        iid, iid2 = iid2, iid
    db.upsert_listing("i_ours", "vinted", status="posted", url="https://www.vinted.com/items/900", listing_id="900")
    shop = {"site": "vinted", "at": iso(NOW), "complete": True, "total": 4, "source": "wardrobe", "listings": [
        {"id": "900", "title": "Ours", "price": "20.0", "photos": 3, "is_closed": False, "is_hidden": False,
         "is_draft": False, "is_reserved": False, "brand": "", "cover": "https://v/ours.jpg"},
        {"id": "901", "title": "Zara blouse", "price": "35.0", "photos": 2, "is_closed": False, "is_hidden": False,
         "is_draft": False, "is_reserved": False, "brand": "Zara", "cover": "https://v/901.jpg"},
        {"id": "902", "title": "Levi's jeans", "price": "50.0", "photos": 2, "is_closed": False, "is_hidden": True,
         "is_draft": False, "is_reserved": False, "brand": "Levi's", "cover": "https://v/902.jpg"},
        {"id": "903", "title": "Ten dragon eggs", "price": "2.0", "photos": 3, "is_closed": False,
         "is_hidden": False, "is_draft": True, "is_reserved": False, "brand": "", "cover": "https://v/903.jpg"}]}
    folder = s.path("db").parent / "shops"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "vinted.json").write_text(json.dumps(shop), encoding="utf-8")
    elsewhere = imports.her_listings_elsewhere(s, db)
    assert [x["url"] for x in elsewhere["vinted"]] == ["https://www.vinted.com/items/901",
                                                       "https://www.vinted.com/items/902"]
    covers = {"https://v/901.jpg": fetcher()(f"https://cdn/{SHE}/l_1c.jpg"),
              "https://v/902.jpg": fetcher()(f"https://cdn/{other}/l_5c.jpg")}
    found = imports.find_duplicates(s, db, elsewhere, fetch=fetcher(covers))
    assert found[SHE]["vinted"]["verdict"] == "sure"
    assert found[other]["vinted"]["verdict"] == "doubt" and found[other]["vinted"]["hidden"]
    assert "hidden there" in imports.left_out(imports.row_of_item(db, iid2), "vinted")
    for i in (iid, iid2):
        processed(s, db, i)
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    v = db.listing(iid, "vinted")
    assert v["status"] == "posted" and v["url"] == "https://www.vinted.com/items/901" and v["listing_id"] == "901"
    assert db.listing(iid2, "vinted") is None                       # her hidden one: nothing posted beside it


def test_photos_that_differ_are_no_duplicate(s, db):
    [iid] = made(s, db, listing(SHE, "Zara blouse"))
    other = picture(999)
    found = imports.find_duplicates(s, db, elsewhere_with("https://www.vinted.com/items/333", "Levi's jeans",
                                                          "https://v/o.jpg"), fetch=fetcher({"https://v/o.jpg": other}))
    assert found == {}


# ---------------------------------------------------------------- the price, the clock

def test_her_price_is_every_sites_price_by_the_existing_formulas(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara top", price=40))
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    assert db.item(iid)["owner_price"] == 40 and db.item(iid)["status"] == "posted"
    assert db.listing(iid, "depop")["price"] == 40 and db.listing(iid, "vinted")["price"] == 40
    from thrift_agent.ebay import fees
    assert imports._site_price(None, "ebay", 40.0) == f"≈${fees.price_for(40):g}"


def test_the_clock_starts_on_its_new_sites_never_her_old_poshmark_date(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    monkeypatch.setattr(pricedrop, "_now", lambda: NOW)
    [iid] = made(s, db, listing(SHE, "Zara top", created="2026-05-02T10:00:00-07:00"))
    processed(s, db, iid)
    rows = db.listings_for(iid)
    assert pricedrop.clock_of(db, iid, rows, NOW) is None              # her Poshmark listing alone: no clock
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    db.upsert_listing(iid, "depop", status="posted", url="https://www.depop.com/products/x-1/", posted_at=iso(NOW))
    clock = pricedrop.clock_of(db, iid, db.listings_for(iid), NOW + timedelta(days=8))
    assert clock == NOW + timedelta(days=7)                            # Vinted not up yet: 7 days after Depop
    db.upsert_listing(iid, "vinted", status="posted", url="https://www.vinted.com/items/9",
                      posted_at=iso(NOW + timedelta(hours=2)))
    assert pricedrop.clock_of(db, iid, db.listings_for(iid), NOW) == NOW + timedelta(hours=2)
    assert pricedrop.relist_due(db, db.item(iid), None, NOW) == NOW + timedelta(hours=2, days=30)


@pytest.mark.posh_relists        # WO74 §8 5: Poshmark's relists are off by default now
def test_the_day_30_relist_deletes_her_poshmark_listing_and_posts_it_fresh_at_her_price(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    monkeypatch.setattr(rc, "_now", lambda: NOW + timedelta(days=31))
    monkeypatch.setattr(pricedrop, "_now", lambda: NOW + timedelta(days=31))
    [iid] = made(s, db, listing(SHE, "Zara top", price=40))
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    for mp, url in (("depop", "https://www.depop.com/products/x-1/"), ("vinted", "https://www.vinted.com/items/9")):
        db.upsert_listing(iid, mp, status="posted", url=url, posted_at=iso(NOW))
    later = NOW + timedelta(days=31)
    assert [i for i, _ in rc.due(s, db, later)] == [iid]
    n = rc.start(s, db, iid, NOW + timedelta(days=30), later)
    sites = {r["marketplace"]: r for r in db.conn.execute("SELECT * FROM relist_sites WHERE cycle=?", (n,))}
    assert sites["poshmark"]["state"] == "due" and SHE in sites["poshmark"]["old_url"]
    assert sites["poshmark"]["price"] == 40
    rc._requeue(s, db, sites["poshmark"], later)                       # gone by Poshmark's own data: posted fresh
    row = db.listing(iid, "poshmark")
    fields = loads(row["fields_json"])
    assert row["status"] == "queued" and "adopted" not in fields and fields["relisted_from"] == sites["poshmark"]["old_url"]
    assert db.item(iid)["status"] == "ready"


# ---------------------------------------------------------------- the improved text on every site

def test_the_improved_text_goes_on_her_poshmark_listing_by_one_text_edit_no_brand(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "zara blouse!!", description="cute"))
    processed(s, db, iid, title="Zara Satin Blouse White size M", description="White satin blouse.")
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    rows = db.conn.execute("SELECT * FROM listing_edits WHERE item_id=?", (iid,)).fetchall()
    assert [(r["marketplace"], r["kind"]) for r in rows] == [("poshmark", "text")]
    p = loads(rows[0]["payload"])
    assert p["title"] == "Zara Satin Blouse White size M" and p["description"] == "White satin blouse."
    assert p["expect_title"] == "zara blouse!!" and p["expect_description"] == "cute"
    assert "brand" not in p
    assert not db.conn.execute("SELECT 1 FROM listing_edits WHERE kind='brand'").fetchone()
    render = loads(db.item(iid)["renders"])["poshmark"]
    assert render["title"] == "Zara Satin Blouse White size M"         # the new sites' rows are mapped from it


def test_keep_her_text_keeps_her_wording_everywhere(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara blouse so pretty", description="Her own words."))
    db.kv_set(imports.PLAN_KEY, json.dumps({"sent": True}))
    assert "Her own wording stays" in imports.answer(s, db, "keep", "zara pretty")
    processed(s, db, iid)
    it = db.item(iid)
    assert it["owner_title"] == "Zara blouse so pretty"
    assert loads(it["renders"])["poshmark"]["description"] == "Her own words."
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    assert not db.conn.execute("SELECT 1 FROM listing_edits").fetchone()   # nothing to change on her listing


def test_her_later_hand_edit_wins_her_original_is_never_one(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "zara blouse", description="cute", brand="Zara"))
    processed(s, db, iid, title="Zara Satin Blouse White size M", description="White satin blouse.")
    row = db.listing(iid, "poshmark")
    assert handedits.differences(s, db, row, {"title": "zara blouse", "description": "cute", "brand": "Zara"}) == {}
    assert handedits.differences(s, db, row, {"title": "Zara Satin Blouse White size M"}) == {}
    got = handedits.differences(s, db, row, {"title": "Zara Silk Blouse — her new words"})
    assert got == {"title": "Zara Silk Blouse — her new words"}


# ---------------------------------------------------------------- the pace

def test_nothing_is_let_in_before_go_or_while_the_relist_boost_runs(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara top"))
    processed(s, db, iid)
    assert imports.let_in(s, db, NOW) == [] and imports.started(s, db, NOW) == "waiting for “go”"
    db.kv_set(imports.GO_KEY, "{}")
    s.data["relist_cycle"] = {"boost": {"per_day": "all", "from": "2026-11-29", "until": "2026-12-01"}}
    # the owner, 2026-11-30: "start the import as soon as the relisting is finished" — a boost item still in line
    # holds them; none left (an open offer is no relisting under way) → they run on the boost's own day
    db.conn.execute("INSERT INTO relist_cycles (item_id, cycle, state, started_at, updated_at) VALUES ('i_old', 1, "
                    "'running', ?, ?)", (iso(NOW - timedelta(hours=3)), iso(NOW)))
    db.conn.execute("INSERT INTO relist_sites (item_id, marketplace, cycle, state, updated_at) VALUES ('i_old', "
                    "'depop', 1, 'due', ?)", (iso(NOW),))
    assert imports.let_in(s, db, NOW) == [] and "speed-up" in imports.started(s, db, NOW)
    db.conn.execute("UPDATE relist_sites SET state='skipped', why='an open offer' WHERE item_id='i_old'")
    assert imports.started(s, db, NOW) is None
    # in line on a site that can't delete today (live: Vinted slowed to 10 a day, two held until midnight)
    db.conn.execute("UPDATE relist_sites SET state='due', why=NULL WHERE item_id='i_old'")
    monkeypatch.setattr(rc, "hold", lambda s_, db_, site, now=None: "Depop is back to its old pace" if site == "depop"
                        else None)
    assert imports.started(s, db, NOW) is None
    assert imports.let_in(s, db, NOW) == [iid]


def test_per_day_and_the_oldest_listing_first(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    s.data["imports"]["per_day"] = 2
    recs = [listing(f"{n:024x}", f"Zara top {n}", created=f"2026-0{n}-01T10:00:00-07:00") for n in (5, 3, 4, 2)]
    ids = made(s, db, *recs)
    for iid in ids:
        processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    got = imports.let_in(s, db, NOW)
    assert [db.item(i)["import_of"] for i in got] == [f"{2:024x}", f"{3:024x}"]
    assert imports.let_in(s, db, NOW + timedelta(minutes=5)) == []      # today's are let in
    assert len(imports.let_in(s, db, NOW + timedelta(days=1))) == 2     # the next New York day: the next two


def test_a_site_with_no_room_today_holds_the_imports(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara top"))
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    monkeypatch.setattr(imports, "room", lambda s_, db_, mp, now=None: 0 if mp == "vinted" else 5)
    assert imports.let_in(s, db, NOW) == []


def test_ebay_over_its_free_listings_goes_next_month(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted", "ebay"])
    recs = [listing(f"{n:024x}", f"Zara top {n}", created=f"2026-0{n}-01T10:00:00-07:00") for n in (2, 3)]
    a, b = made(s, db, *recs)
    for iid in (a, b):
        processed(s, db, iid)
    db.kv_set(imports.PLAN_KEY, json.dumps({"sent": True, "ebay": {"2026-12": 1}}))
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    assert db.listing(a, "ebay")["status"] == "queued"
    assert db.listing(b, "ebay") is None and imports.late_sites(db, b) == ["ebay"]
    assert db.listing(b, "depop")["status"] == "queued"                 # the other sites don't wait
    assert imports.let_in_late(s, db, NOW + timedelta(hours=1)) == []   # December's room is used
    assert imports.let_in_late(s, db, datetime(2027, 1, 1, 20, 0, tzinfo=UTC)) == [b]
    assert "ebay" in imports.clock_skip(db, b)                         # a month late: it never moves the clock


def test_the_plan_says_when_ebays_free_listings_would_run_out(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted", "ebay"])
    s.data["imports"]["ebay_free"] = 12                                # 12 free − 10 kept: room for 2
    ids = made(s, db, *[listing(f"{n:024x}", f"Zara top {n}") for n in range(1, 5)])
    for iid in ids:
        processed(s, db, iid)
    text = "\n".join(imports.plan_messages(s, db, NOW))
    assert "2 go in 2026-12, the other 2 from 2027-01-01" in text


def test_skip_keeps_an_item_out_for_good(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [a, b] = made(s, db, listing("1" * 24, "Zara red dress"), listing("2" * 24, "Levi's jeans"))
    for iid in (a, b):
        processed(s, db, iid)
    db.kv_set(imports.PLAN_KEY, json.dumps({"sent": True}))
    assert "Zara red dress" in imports.answer(s, db, "skip", "red dress")
    db.kv_set(imports.GO_KEY, "{}")
    assert imports.let_in(s, db, NOW) == [b]
    assert imports.row_of_item(db, a)["state"] == imports.SKIPPED and db.listing(a, "depop") is None


def test_a_site_that_pushes_back_halves_the_pace_said_once(s, db, said, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    monkeypatch.setattr(crosslist, "account_blocked", lambda db_, mp: False)
    [iid] = made(s, db, listing(SHE, "Zara top"))
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    db.upsert_listing(iid, "vinted", status="failed", error="Vinted refused the form: too many items, try again later")
    db.conn.execute("UPDATE listings SET updated_at=? WHERE item_id=? AND marketplace='vinted'", (iso(NOW), iid))
    assert imports.pushback(s, db, NOW) == ["vinted"]
    assert imports.per_day(s, db) == 6 and said.ops[-1].startswith("🐢 Vinted pushed back")
    assert imports.pushback(s, db, NOW) == []                           # once


# ---------------------------------------------------------------- what she sees

def test_one_silent_card_once_live_on_its_first_new_site(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    sent = []

    class Bot:
        chat_id = "-100"

        def send_message(self, text, parse_mode=None, silent=False):
            sent.append((text, silent))
            return 77
    monkeypatch.setattr(approve, "bot_for", lambda s_: Bot())
    [iid] = made(s, db, listing(SHE, "Zara top"))
    processed(s, db, iid)
    assert crosslist.announce(s, db, iid) is None and iid not in crosslist.cards_due(db)   # her listing alone
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    db.upsert_listing(iid, "depop", status="posted", url="https://www.depop.com/products/x-1/", posted_at=iso(NOW))
    assert iid in crosslist.cards_due(db)
    text = crosslist.announce(s, db, iid)
    assert text and sent and sent[0][1] is True                         # silent
    assert SHE in text and "depop.com/products/x-1" in text             # her Poshmark listing's link too


def test_progress_line_once_a_day_and_the_beat(s, db, said, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara top"))
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    for mp, url in (("depop", "https://www.depop.com/products/x-1/"), ("vinted", "https://www.vinted.com/items/9")):
        db.upsert_listing(iid, mp, status="posted", url=url, posted_at=iso(NOW))
    imports.follow(s, db, NOW)
    assert imports.row_of_item(db, iid)["state"] == imports.DONE
    line = imports.progress(s, db, NOW)
    assert line.startswith("📥 Imported 1 of 1 · Depop 1 · Vinted 1")
    assert imports.progress(s, db, NOW + timedelta(hours=1)) is None
    assert imports.beat(s, db, NOW) == {"day": "2026-12-01", "today": 1, "total": 1, "live": 1, "waiting": 0}


def test_import_items_never_hold_her_lane(s, db):
    [iid] = made(s, db, listing(SHE, "Zara top"))
    assert approve.queue(db, "real") == [] and approve.queue(db, "test") == []
    assert approve.processing_order(db) == [(approve.NEW_ITEM, iid)]


def test_the_take_downs_reach_her_original_poshmark_listing(s, db):
    """A sale elsewhere takes every other posted row down (thrift-api: by the row's address and id) — her Poshmark
    listing is the item's Poshmark row, so /sync hands thrift-api its id and address."""
    from thrift_agent import sales
    [iid] = made(s, db, listing(SHE, "Zara top"))
    doc = sales.listing_doc(db, iid, "poshmark")
    assert doc["status"] == "posted" and doc["listing_id"] == SHE and SHE in doc["url"]
    assert sales.item_doc(db, iid)["created_at"].startswith("2026-05-02")   # never one of today's shares


def test_her_words_in_the_private_chat():
    assert imports.command("go") == ("go", "")
    assert imports.command("Go imports!") == ("go", "")
    assert imports.command("skip red dress") == ("skip", "red dress")
    assert imports.command("keep her text") == ("keep", "")
    assert imports.command("keep her text zara blouse") == ("keep", "zara blouse")
    assert imports.command("keep her lower price zara") is None
    assert imports.command("go titles") is None


def test_the_plan_lists_counts_pace_batch_and_examples(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    s.data["imports"]["start"] = "2026-12-01"
    ids = made(s, db, *[listing(f"{n:024x}", f"Zara top {n}") for n in range(1, 7)])
    for iid in ids:
        processed(s, db, iid)
    msgs = imports.plan_messages(s, db, datetime(2026, 11, 30, 10, 0, tzinfo=UTC))
    text = "\n".join(msgs)
    assert "To import: 6 items — Depop 6 · Vinted 6" in text
    assert "Day 1 (Tue Dec 1)" in text and "Poshmark $40 (hers) · Depop $40 · Vinted $40" in text
    assert text.count("HERS:") == 5 and text.count("MINE:") == 5
    assert "Reply “go” to start" in text
    assert all(len(m) <= 4096 for m in msgs)


# ---------------------------------------------------------------- the owner's word on 2026-11-30 (after "go")

def _doubt(s, db, title, site="vinted", url="https://www.vinted.com/items/222", seed=1, lid=SHE):
    made(s, db, listing(lid, title, seed=seed, brand=title.split()[0], size="M", price=35))
    imports.find_duplicates(s, db, {site: [{"url": url, "title": f"{title} size M", "text": f"{title} size M",
                                            "cover": None, "price": "35.00"}]}, fetch=fetcher())
    row = next(r for r in imports.rows(db) if r["listing_id"] == lid)
    assert imports.dups_of(row)[site]["verdict"] == "doubt"
    return row["item_id"]


def test_her_word_on_a_doubt_listed_adopts_not_listed_posts(s, db, said, monkeypatch):
    """The owner, 2026-11-30: "Ask her … (already listed by her or not). Until she answers, keep them off those sites."
    One question privately; "listed <words>" → her Vinted listing is the item's; "not listed <words>" → it goes up."""
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    iid = _doubt(s, db, "Madewell Alexa Chung size 28 Blue Denim Maxi Skirt")
    processed(s, db, iid)
    db.kv_set(imports.PLAN_KEY, json.dumps({"sent": True}))
    text = imports.ask_doubts(s, db, NOW)
    assert said.ops == [text] and "Madewell Alexa Chung" in text and "items/222" in text and "“listed" in text
    assert imports.command("listed madewell alexa") == ("listed", "madewell alexa")
    assert imports.command("Not listed madewell alexa") == ("not_listed", "madewell alexa")
    assert imports.pending(db)
    out = imports.answer(s, db, "listed", "madewell alexa chung")
    assert out.startswith("✓ Hers already") and "Vinted" in out
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    v = db.listing(iid, "vinted")
    assert v["status"] == "posted" and v["url"] == "https://www.vinted.com/items/222"      # hers: adopted


def test_not_listed_after_its_let_in_goes_up_there_at_once(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    iid = _doubt(s, db, "Southern Tide Haisley Stripe Crew Neck Sweater")
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    assert db.listing(iid, "vinted") is None and db.listing(iid, "depop")["status"] == "queued"
    assert imports.answer(s, db, "not_listed", "southern tide haisley").startswith("✓ Not listed by her")
    assert db.listing(iid, "vinted")["status"] == "queued"
    assert imports.left_out(imports.row_of_item(db, iid), "vinted") is None
    assert "No doubtful import" in imports.answer(s, db, "listed", "southern tide haisley")    # settled already


def test_a_depop_doubt_listed_by_her_stays_off_depop(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    iid = _doubt(s, db, "Billabong Natural Straw Wide Brim Sun Hat", site="depop",
                 url="https://www.depop.com/products/her-billabong-straw-hat/")
    processed(s, db, iid)
    imports.answer(s, db, "listed", "billabong straw")
    row = imports.row_of_item(db, iid)
    assert "isn't the agent's" in imports.left_out(row, "depop") and "depop" not in imports.targets(s, db, row)


def test_the_owners_brand_fix_writes_it_again_and_reaches_her_poshmark_listing(s, db, monkeypatch):
    """The owner, 2026-11-30: "Barley Mischka" → Badgley Mischka (the label)."""
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Barley Mischka heels pump ivory satin 7,5 size bride shoes",
                                brand="barley mischka", department="Women", category="Shoes", size="7.5"))
    processed(s, db, iid)
    assert imports.fix(s, db, "barley mischka", brand="Badgley Mischka").startswith("✓")
    it = db.item(iid)
    assert it["owner_brand"] == "Badgley Mischka" and it["status"] == "new"
    processed(s, db, iid, title="Badgley Mischka Cher Crystal Satin Pumps Ivory size 7.5")
    notes = imports.data_of(imports.row_of_item(db, iid))["notes"]
    assert any("“barley mischka” → “Badgley Mischka”" in n for n in notes)
    db.kv_set(imports.GO_KEY, "{}")
    imports.let_in(s, db, NOW)
    kinds = {(r["marketplace"], r["kind"]) for r in db.conn.execute("SELECT * FROM listing_edits")}
    assert ("poshmark", "brand") in kinds and ("poshmark", "text") in kinds


def test_the_owners_text_fix_is_made_everywhere_and_kept(s, db):
    """The owner, 2026-11-30: the Nike cleats are MG, as her title says — not Turf."""
    [iid] = made(s, db, listing(SHE, "Nike MERCURIAL SUPERFLY 8 ACADEMY MG 'BRIGHT CRIMSON INDIGO", brand="Nike"))
    db.set_item(iid, renders={"poshmark": {"title": "Nike Mercurial Superfly 8 Academy Turf Cleats Red size 11",
                                           "description": "Turf cleats with a firm grip."},
                              "depop": {"description": "Nike Mercurial Turf Cleats\n\nTurf cleats."}},
                status=imports.STATUS)
    out = imports.fix(s, db, "mercurial superfly", replace="Turf=>MG")
    assert out.startswith("✓") and "3 fields" in out
    it = db.item(iid)
    r = loads(it["renders"])
    assert "Turf" not in json.dumps(r) and r["poshmark"]["title"] == "Nike Mercurial Superfly 8 Academy MG Cleats Red size 11"
    assert it["owner_title"] == r["poshmark"]["title"]
    assert "isn't in" in imports.fix(s, db, "mercurial superfly", replace="Firm Ground=>FG")


def test_per_the_sellers_note_never_stays_in_a_listing(s, db):
    """The owner, 2026-11-30: "Remove 'per the seller's note' phrasing from every listing text; state the fact
    plainly." — in the copy's own cleaning (every item) and, once, in the imports written before."""
    from thrift_agent.brain.copy import no_attribution
    assert no_attribution("Clear lenses with a blue-light coating per the seller's note. Gently pre-loved.") == \
        "Clear lenses with a blue-light coating. Gently pre-loved."
    assert no_attribution("The seller notes that it was worn twice.") == "It was worn twice."
    assert no_attribution("Per the seller, never worn.") == "Never worn."
    assert no_attribution("Soft knit (per seller) with a crew neck.") == "Soft knit with a crew neck."
    assert no_attribution("Perfect for any occasion. Original retail $200.") == \
        "Perfect for any occasion. Original retail $200."
    [iid] = made(s, db, listing(SHE, "Vogue glasses", brand="Vogue"))
    db.set_item(iid, status=imports.STATUS, renders={"poshmark": {
        "title": "Vogue Cat-Eye Eyeglasses Frames Black",
        "description": "Clear lenses with a blue-light coating per the seller's note. Original retail $250."}})
    db.kv_set(imports.REPAIR_KEY, "3")
    assert iid in imports.repair(db)
    assert loads(db.item(iid)["renders"])["poshmark"]["description"] == \
        "Clear lenses with a blue-light coating. Original retail $250."


def test_the_imports_wait_for_not_before(s, db, monkeypatch):
    """Alex, 2026-11-30 evening: the owner's corrections land on the items before the first import goes up."""
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    [iid] = made(s, db, listing(SHE, "Zara top"))
    processed(s, db, iid)
    db.kv_set(imports.GO_KEY, "{}")
    s.data["imports"]["not_before"] = iso(NOW + timedelta(minutes=30))
    assert imports.let_in(s, db, NOW) == [] and imports.started(s, db, NOW).startswith("held until 3:30 PM")
    assert imports.let_in(s, db, NOW + timedelta(minutes=31)) == [iid]


# ---------------------------------------------------------------- the rush (the owner, 2026-11-30 ~7 PM)

NOV_EVE = datetime(2026, 12, 1, 1, 0, tzinfo=UTC)          # Mon Nov 30, 8:00 PM in New York
AFTER_MIDNIGHT = datetime(2026, 12, 1, 5, 5, tzinfo=UTC)   # Tue Dec 1, 12:05 AM


def _rush(s, db, n=6):
    s.data["imports"].update(per_day="all", rush={"until": "2026-12-02T00:00:00-05:00",
                                                  "caps": {"depop": 60, "vinted": 60, "ebay": 60}})
    ids = made(s, db, *[listing(f"{k:024x}", f"Zara top number {k}", seed=k) for k in range(1, n + 1)])
    for iid in ids:
        processed(s, db, iid)
    db.kv_set(imports.PLAN_KEY, json.dumps({"sent": True, "ebay": {"2026-12": 139}}))
    db.kv_set(imports.GO_KEY, "{}")
    return ids


def test_the_rush_lets_every_import_in_at_once_and_ebay_from_december(s, db, monkeypatch):
    """"all 44 up tonight, not 12 a day" — each item queued on every site it goes to (one site never holds the
    others); eBay "all 44 right after midnight, on December's free listings. Never a paid listing"."""
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted", "ebay"])
    ids = _rush(s, db)
    for k in range(30):                                   # Depop's 25 of today already taken: no room check in the rush
        db.upsert_listing(f"i_other{k}", "depop", status="posted", url=f"https://www.depop.com/products/o{k}/",
                          posted_at=iso(NOV_EVE - timedelta(hours=1)))
    assert imports.per_day(s, db) == imports.ALL
    assert sorted(imports.let_in(s, db, NOV_EVE)) == sorted(ids)
    for iid in ids:
        assert db.listing(iid, "depop")["status"] == "queued" and db.listing(iid, "vinted")["status"] == "queued"
        assert db.listing(iid, "ebay") is None and imports.late_sites(db, iid) == ["ebay"]    # November: none
    assert imports.let_in_late(s, db, NOV_EVE) == []
    assert sorted(imports.let_in_late(s, db, AFTER_MIDNIGHT)) == sorted(ids)                   # December's
    assert all(db.listing(iid, "ebay")["status"] == "queued" for iid in ids)


def test_the_rush_raises_the_caps_until_all_are_up_and_stops_new_relists(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    ids = _rush(s, db, n=2)
    assert crosslist.daily_cap(s, "depop", db, NOV_EVE) == 60 and crosslist.daily_cap(s, "depop") == 25
    monkeypatch.setattr(rc, "on", lambda *a, **k: True)
    monkeypatch.setattr(rc, "guard", lambda *a, **k: None)
    monkeypatch.setattr(rc, "due", lambda *a, **k: ["i_due"])
    assert rc.plan(s, db, NOV_EVE) == []                  # "until all 44 are up, imports go before new relists"
    imports.let_in(s, db, NOV_EVE)
    for iid in ids:
        for mp in ("depop", "vinted"):
            db.upsert_listing(iid, mp, status="posted", url=f"https://x/{iid}/{mp}", posted_at=iso(NOV_EVE))
    imports._UP.clear()
    assert imports.rush(s, db, NOV_EVE) is None and crosslist.daily_cap(s, "depop", db, NOV_EVE) == 25
    s.data["imports"]["rush"]["until"] = iso(NOV_EVE - timedelta(minutes=1))
    assert imports.rush(s, db, NOV_EVE) is None                                  # Wed Dec 2 at the latest


def test_the_imports_wait_for_the_release_of_the_corrections(s, db, monkeypatch):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted"])
    ids = _rush(s, db, n=1)
    s.data["imports"]["hold_for_release"] = True
    assert imports.let_in(s, db, NOV_EVE) == [] and "--release" in imports.started(s, db, NOV_EVE)
    db.kv_set(imports.RELEASE_KEY, "{}")
    assert imports.let_in(s, db, NOV_EVE) == ids


def _refused(db, iid, n):
    for _ in range(n):
        db.log(iid, "post_failed", {"mp": "vinted", "error": "Vinted refused the form: $9.00: Price must be greater "
                                                             "than or equal to 1.0"})


def test_a_refusal_its_own_retry_clears_never_slows_a_site(s, db, monkeypatch, said):
    """The owner, 2026-11-30: live, ONE refusal of the $105 listing (it went up on its retry 38 minutes later) slowed
    Vinted to 10 relists a day. Only a second refusal of the same listing counts; the slowdown made of one cleared
    refusal is lifted."""
    s.data["relist_cycle"] = {"boost": {"per_day": "all", "from": "2026-11-29", "until": "2026-12-01"}}
    db.conn.execute("INSERT INTO relist_cycles (item_id, cycle, state, started_at, updated_at) VALUES ('i_9df', 1, "
                    "'running', ?, ?)", (iso(NOW), iso(NOW)))
    db.conn.execute("INSERT INTO relist_sites (item_id, marketplace, cycle, state, updated_at) VALUES ('i_9df', "
                    "'vinted', 1, 'deleted', ?)", (iso(NOW),))
    db.upsert_listing("i_9df", "vinted", status="failed", error="Vinted refused the form: $9.00: Price must be "
                                                                "greater than or equal to 1.0")
    _refused(db, "i_9df", 1)
    assert rc.pushback(s, db, NOW) == [] and "vinted" not in rc.slowed(db)
    _refused(db, "i_9df", 1)
    assert rc.pushback(s, db, NOW) == ["vinted"]                                 # refused twice: a pushback
    # the live case: slowed by ONE refusal, the listing went up on its retry → lifted, said once
    db.kv_set(rc.SLOW, json.dumps({"vinted": {"since": iso(NOW), "why": "it refused a fresh listing: Vinted refused "
                                                                        "the form: $9.00 …"}}))
    db.conn.execute("DELETE FROM events WHERE kind='post_failed'")
    _refused(db, "i_9df", 1)
    db.kv_set(rc.FAILS, json.dumps([{"key": "i_9df:vinted:1", "item": "i_9df", "site": "vinted", "cycle": 1,
                                     "why": "its new listing failed: Vinted refused the form: $9.00", "at": iso(NOW)}]))
    assert rc.unslow_cleared(s, db, NOW) == []                                   # not up yet: still slowed
    db.upsert_listing("i_9df", "vinted", status="posted", url="https://www.vinted.com/items/11028803700")
    assert rc.unslow_cleared(s, db, NOW) == ["vinted"] and "vinted" not in rc.slowed(db)
    assert any("back to its full pace" in x for x in said.ops)
    assert rc.unslow_cleared(s, db, NOW) == []


def test_the_rush_line_every_hour(s, db, monkeypatch, said):
    monkeypatch.setattr(crosslist, "enabled", lambda s_: ["depop", "vinted", "ebay"])
    ids = _rush(s, db, n=3)
    imports.let_in(s, db, NOV_EVE)
    db.upsert_listing(ids[0], "depop", status="posted", url="https://www.depop.com/products/a/", posted_at=iso(NOV_EVE))
    imports.follow(s, db, NOV_EVE)
    text = imports.rush_progress(s, db, NOV_EVE)
    assert text.startswith("📥 Imported 1 of 3 · Depop 1/3 · Vinted 0/3 · eBay 0/3 (from midnight)")
    assert "Poshmark text 0/3" in text and "waiting:" in text and "Depop 2 in line" in text
    assert imports.rush_progress(s, db, NOV_EVE + timedelta(minutes=30)) is None
    assert imports.rush_progress(s, db, NOV_EVE + timedelta(minutes=61)) is not None
