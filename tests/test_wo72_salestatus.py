"""WO72 (the owner, 2026-11-29: "agent needs to see each platform sold orders and open chats to see if it was shipped"):
every open sale's status from its site two ways — the sold orders (orders.py) and, whenever they didn't settle it, the
sale's own page (salestatus.py) — and a failing orders read said every day, not once."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from thrift_agent import notify, orders, sales, salestatus
from thrift_agent.db import DB

NOW = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)          # Sun 3:00 PM New York


def a_sale(**kw) -> dict:
    """The Birkenstock Rio sale as thrift-api holds it (live 2026-11-28: sold on Vinted, its transaction id from the
    email, ship by Dec 7)."""
    out = {"id": "s_7666ff287e5a", "marketplace": "vinted", "order_id": "24613100136", "item_id": "i_261109_a43290",
           "title": "Birkenstock Rio Kids Sandals Silver & White, Toddler size 8, New with Tags",
           "sold_at": "2026-11-28T18:10:14+00:00", "ship_by": "2026-12-07", "status": "matched", "shipped_at": None,
           "listing_url": "https://www.vinted.com/items/10735101147"}
    out.update(kw)
    return out


class FakeApi:
    def __init__(self, rows, refuse_unsettled: bool = False):
        self.rows, self.asked, self.refuse = rows, [], refuse_unsettled

    def get(self, path, params=None):
        self.asked.append((path, dict(params or {})))
        if self.refuse and (params or {}).get("state") == "unsettled":
            raise sales.ApiError("HTTP 400: state is open, matched, …", 400)
        return {"sales": self.rows}


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "state.db")


@pytest.fixture
def said(monkeypatch):
    out = []
    monkeypatch.setattr(notify, "say", out.append)
    return out


@pytest.fixture
def posted(monkeypatch):
    out = []
    monkeypatch.setattr(sales, "call", lambda db, path, body: out.append((path, json.loads(json.dumps(body)))) or True)
    return out


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi([a_sale()])
    monkeypatch.setattr(sales, "api", lambda: fake)
    salestatus.forget_cache()
    yield fake
    salestatus.forget_cache()


def run(coro):
    return asyncio.run(coro)


def state(**kw) -> dict:
    out = {"ok_at": NOW - timedelta(hours=1), "failed_at": None, "fails": 0, "since": None, "warned_on": None,
           "seen": {}, "seen_sales": set()}
    out.update(kw)
    return out


# ---------------------------------------------------------------- which sales, and when

def test_the_four_reasons_to_read_a_sales_own_page():
    sale = a_sale(sold_at="2026-11-29T18:00:00+00:00", ship_by="2026-12-07")          # sold 2 h ago
    assert salestatus.reasons(sale, state(fails=2, ok_at=None), NOW) == ["its orders read failed"]
    assert salestatus.reasons(sale, state(), NOW) == ["not in its orders read"]
    assert salestatus.reasons(sale, state(seen={"24613100136": "orders"}), NOW) == []   # settled by the first way
    older = a_sale(order_status="to_ship")                                              # sold 26 h ago, still to ship
    assert salestatus.reasons(older, state(seen={"24613100136": "orders"}), NOW) == ["still to ship 24 h after the sale"]
    soon = a_sale(sold_at="2026-11-29T18:00:00+00:00", ship_by="2026-11-30")             # ship by tomorrow
    assert salestatus.reasons(soon, state(seen={"24613100136": "orders"}), NOW) == ["its ship-by is today or tomorrow"]
    # Poshmark's sweep read the order's own page itself: no second read for being still to ship
    posh = a_sale(marketplace="poshmark", order_id="6b0a5f057ec1842e2b8dc08e", order_status="to_ship")
    assert salestatus.reasons(posh, state(seen={"6b0a5f057ec1842e2b8dc08e": "order page"}), NOW) == []


def test_a_settled_sale_is_never_read_again():
    assert salestatus.is_settled(a_sale(shipped_at="2026-11-29T15:00:00+00:00"))
    assert salestatus.is_settled(a_sale(status_seen="delivered")) and salestatus.is_settled(a_sale(status="cancelled"))
    assert not salestatus.is_settled(a_sale(status_seen="to_ship"))


def test_when_a_run_is_due(db):
    site = "vinted"
    assert salestatus.due(db, site, NOW - timedelta(hours=2)) is None                  # 1:00 PM, nothing asked
    salestatus.ask(db, site, NOW)                                                       # a sweep ran (worked or not)
    assert salestatus.due(db, site, NOW) == "sweep"
    salestatus._put(db, salestatus.KV_RUN, site, {"asked_at": salestatus._kv(db, salestatus.KV_ASKED)[site],
                                                    "soon_at": salestatus._iso(NOW)})
    assert salestatus.due(db, site, NOW + timedelta(minutes=5)) is None
    assert salestatus.due(db, site, NOW + timedelta(hours=2)) == "soon"                # every 2 h from 2:00 PM
    evening = datetime(2026, 11, 30, 1, 31, tzinfo=timezone.utc)                       # 8:31 PM New York
    assert salestatus.due(db, site, evening) == "evening"
    salestatus.request_all(db, [site])
    assert salestatus.due(db, site, NOW) == "now"


def test_the_open_sales_come_from_thrift_api_and_an_older_api_is_asked_for_its_open_ones(db, monkeypatch):
    fake = FakeApi([a_sale(), a_sale(id="s_2", marketplace="poshmark")], refuse_unsettled=True)
    monkeypatch.setattr(sales, "api", lambda: fake)
    salestatus.forget_cache()
    got = salestatus.open_sales(db, "vinted")
    assert [s["id"] for s in got] == ["s_7666ff287e5a"]
    assert [p["state"] for _, p in fake.asked] == ["unsettled", "open"]
    salestatus.forget_cache()


# ---------------------------------------------------------------- one turn: a sale read and sent

def test_a_turn_reads_the_sale_and_sends_it_tied_to_the_sale(db, api, posted, said):
    orders.failing(db, "vinted", "RuntimeError: orders: Vinted's sold orders answered 404", NOW)
    salestatus.ask(db, "vinted", NOW)
    asked = []

    async def read(sale):
        asked.append(sale["id"])
        return {"status_text": "Order shipped / Shipped", "via": "transaction", "order_id": "24613100136",
                "shipped_at": "2026-11-29T16:00:00Z", "unread": False, "found": True}

    done = run(salestatus.turn(None, db, "vinted", read, NOW, pace=0))
    assert asked == ["s_7666ff287e5a"] and done[0]["status"] == "shipped"
    path, body = posted[-1]
    assert path == "/orders" and body["per_sale"] is True and body["marketplace"] == "vinted"
    entry = body["orders"][0]
    assert entry["sale_id"] == "s_7666ff287e5a" and entry["order_id"] == "24613100136"
    assert entry["status"] == "shipped" and entry["via"] == "transaction" and entry["shipped_at"] == "2026-11-29T16:00:00Z"
    assert entry["read_at"]
    assert "janedoe" not in json.dumps(body)
    # read once a run: the next turn finds nothing more and closes the run
    assert run(salestatus.turn(None, db, "vinted", read, NOW + timedelta(minutes=1), pace=0)) == []
    assert asked == ["s_7666ff287e5a"]
    assert salestatus._kv(db, salestatus.KV_RUN)["vinted"]["started"] is None


def test_a_failed_read_is_tried_again_10_minutes_later_twice_a_run(db, api, posted):
    salestatus.request_all(db, ["vinted"], NOW)
    calls = []

    async def read(sale):
        calls.append(1)
        raise RuntimeError("busy: another vinted job is running")

    run(salestatus.turn(None, db, "vinted", read, NOW, pace=0))
    run(salestatus.turn(None, db, "vinted", read, NOW + timedelta(minutes=1), pace=0))     # not every idle turn
    assert len(calls) == 1
    run(salestatus.turn(None, db, "vinted", read, NOW + timedelta(minutes=11), pace=0))
    run(salestatus.turn(None, db, "vinted", read, NOW + timedelta(minutes=22), pace=0))    # twice a run at most
    assert len(calls) == 2 and posted == []


def test_an_unread_chat_is_never_opened_and_said_once(db, api, posted, said):
    salestatus.request_all(db, ["vinted"], NOW)

    async def read(sale):
        return {"found": False, "unread": True, "maybe": False, "via": "chat"}

    run(salestatus.turn(None, db, "vinted", read, NOW, pace=0))
    salestatus.request_all(db, ["vinted"], NOW + timedelta(hours=1))
    run(salestatus.turn(None, db, "vinted", read, NOW + timedelta(hours=1), pace=0))
    lines = [x for x in said if x.startswith("💬")]
    assert lines == ["💬 Birkenstock Rio Kids Sandals Silver & White, Toddler size 8, New with Tags (Vinted): the buyer "
                     "has an unread message — open the chat in the app; I didn't, to keep it unread."]
    assert posted == []


def test_a_read_that_marked_a_message_read_stops_such_reads_and_is_said(db, api, posted, said):
    salestatus.request_all(db, ["vinted"], NOW)

    async def read(sale):
        return {"status_text": "Order shipped", "via": "transaction", "unread": True, "unread_kept": False}

    run(salestatus.turn(None, db, "vinted", read, NOW, pace=0))
    assert salestatus.marks_read(db)
    assert any(x.startswith("⚠️ Reading the Vinted transaction of Birkenstock") for x in said)
    assert orders.sale_job("vinted", a_sale(), avoid_unread=salestatus.marks_read(db))["avoid_unread"] is True


def test_status_words_we_dont_know_are_said_once_and_nothing_is_sent(db, api, posted, said):
    salestatus.request_all(db, ["vinted"], NOW)

    async def read(sale):
        return {"status_text": "Something new happened", "via": "transaction", "found": True}

    run(salestatus.turn(None, db, "vinted", read, NOW, pace=0))
    assert posted == []
    assert said == ["🔎 Vinted shows an order status I don't know: “Something new happened” — those orders are left as "
                    "they are."]


# ---------------------------------------------------------------- the first way: failures said every day

def test_a_failing_orders_read_is_said_every_day_while_it_lasts(db, said):
    orders._put(db, orders.KV_SWEPT, "vinted", "2026-11-22T19:00:48+00:00")              # the last good one
    err = "RuntimeError: orders: Vinted's sold orders answered 404"
    assert orders.failing(db, "vinted", err, NOW) is False                               # one failure: no line yet
    assert orders.failing(db, "vinted", err, NOW + timedelta(minutes=30)) is True
    assert said == ["⚠️ Vinted's sold orders haven't been read since Sun Nov 22, 2:00 PM — 2 tries in a row failed "
                    "(last: RuntimeError: orders: Vinted's sold orders answered 404). Each open Vinted sale is read "
                    "from its own page meanwhile."]
    assert orders.failing(db, "vinted", err, NOW + timedelta(hours=3)) is False          # once a day
    assert orders.failing(db, "vinted", err, NOW + timedelta(days=1)) is True            # and again the next day
    orders.working(db, "vinted", [{"order_id": "1", "via": "orders"}])
    st = orders.read_state(db, "vinted")
    assert st["fails"] == 0 and st["since"] is None and st["warned_on"] is None and st["seen"] == {"1": "orders"}


def test_a_failed_sweep_counts_says_it_and_asks_for_each_sales_own_page(db, said, posted):
    async def broken():
        raise RuntimeError("orders: Vinted's sold orders answered 404")

    for minutes in (0, 30):
        out = run(orders.sweep(None, db, "vinted", broken, now=NOW + timedelta(minutes=minutes)))
        assert out["status"] == "failed"
    assert orders.read_state(db, "vinted")["fails"] == 2
    assert salestatus._kv(db, salestatus.KV_ASKED).get("vinted")
    assert len([x for x in said if x.startswith("⚠️ Vinted's sold orders")]) == 1


def test_rows_drawn_without_an_order_id_are_tied_to_the_one_open_sale_of_that_title(db, api, posted, said):
    async def drawn():
        return [{"order_id": None, "title": "Birkenstock Rio Kids Sandals Silver & White", "status": "shipped",
                 "status_text": "Order shipped"},
                {"order_id": None, "title": "Zara Textured Tie Top", "status": "completed",
                 "status_text": "Order completed"}]                                      # no open sale: left out

    out = run(orders.sweep(None, db, "vinted", drawn, now=NOW))
    assert out["status"] == "swept" and out["orders"] == 1
    sent = posted[-1][1]["orders"]
    assert [(o["sale_id"], o["order_id"], o["status"], o["via"]) for o in sent] == [
        ("s_7666ff287e5a", "24613100136", "shipped", "orders")]
    assert orders.read_state(db, "vinted")["seen_sales"] == {"s_7666ff287e5a"}


# ---------------------------------------------------------------- the second way's readers

def test_poshmarks_order_page_as_one_sales_status():
    sold = orders.poshmark_sale_status({"inventory_units": [{"status": "sold", "shipment_status": "Shipping Label "
                                                                                                  "Created"}],
                                        "buyer": {"username": "janedoe"}})
    assert sold["status"] == "to_ship" and sold["via"] == "order page" and "janedoe" not in json.dumps(sold)
    waiting = orders.poshmark_sale_status({"inventory_units": [{"status": "seller_shipped",
                                                                 "shipment_status": "Shipping Label Created"}]})
    assert waiting["status"] == "awaiting_scan"
    shipped = orders.poshmark_sale_status({"inventory_units": [{"status": "shipped", "shipped_on": "2026-11-29T10:00"}]})
    assert shipped["status"] == "shipped" and shipped["shipped_at"] == "2026-11-29T10:00"
    assert orders.poshmark_sale_status({"inventory_units": [{"status": "received"}]})["status"] == "completed"
    assert orders.poshmark_sale_status({"status": "cancelled", "inventory_units": [{"status": "sold"}]})["status"] == \
        "cancelled"


class PoshPage:
    """Poshmark as the sale read sees it (live 2026-11-29 9:34 AM: an order page drawn in a tab carries no state): a
    page of its own opened on the sold orders, the order's HTML fetched from it as the sweep does."""
    def __init__(self, html):
        self.html, self.url, self.fetched, self.closed = html, "", [], False

    async def goto(self, url, **kw):
        self.url = url

    async def evaluate(self, js, arg=None):
        self.fetched.append(arg)
        return self.html

    async def content(self):
        return "<html><body>drawn: no state</body></html>"

    async def close(self):
        self.closed = True


class PoshCtx:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page


def test_poshmarks_sale_read_fetches_its_order_page_as_the_sweep_does():
    order = {"inventory_units": [{"status": "shipped", "shipped_on": "2026-11-29T10:00:00-08:00"}],
             "line_items": [{"sku": "i_261109_805a98"}], "buyer": {"username": "janedoe"}}
    page = PoshPage("<script>window.__INITIAL_STATE__ = " + json.dumps({"$_order_details": {"order": order}})
                    + ";</script>")
    got = run(orders.read_poshmark_sale(PoshCtx(page), a_sale(marketplace="poshmark",
                                                             order_id="6b0a5f057ec1842e2b8dc08e")))
    assert page.url == "https://poshmark.com/order/sales" and page.fetched == ["/order/sales/6b0a5f057ec1842e2b8dc08e"]
    assert got["status"] == "shipped" and got["found"] and got["order_id"] == "6b0a5f057ec1842e2b8dc08e"
    assert got["shipped_at"] == "2026-11-29T10:00:00-08:00" and "janedoe" not in json.dumps(got) and page.closed


def test_a_poshmark_sale_without_its_order_id_is_no_failure():
    got = run(orders.read_poshmark_sale(None, a_sale(marketplace="poshmark", order_id=None)))
    assert got == {"found": False, "note": "no Poshmark order id for this sale", "via": "order page"}


class FakePoster:
    def __init__(self, answer):
        self.answer, self.jobs = answer, []

    async def _job(self, mode, payload, timeout):
        self.jobs.append((mode, payload))
        return self.answer


def test_the_extensions_sale_read_is_a_read_only_job_with_ids_only_and_its_answer_mapped(db):
    poster = FakePoster({"event": "result", "sale": {"found": True, "via": "transaction", "order_id": "24613100136",
                                                     "status_text": "Order shipped / Shipped", "unread": False,
                                                     "shipment_updated_at": "2026-11-29T16:00:00Z"}})
    got = run(orders.read_extension_sale(poster, "vinted", a_sale(), db=db))
    assert got["status"] == "shipped" and got["shipped_at"] == "2026-11-29T16:00:00Z" and got["via"] == "transaction"
    mode, payload = poster.jobs[0]
    assert mode == "orders" and payload["orders_url"] == "https://www.vinted.com/my_orders?order_type=sold"
    assert payload["sale"] == {"id": "s_7666ff287e5a", "order_id": "24613100136", "item_id": "i_261109_a43290",
                               "sold_at": "2026-11-28T18:10:14+00:00", "listing_id": "10735101147",
                               "avoid_unread": False}                                     # ids only: no title, no name
    # Depop: a sale found by the photo check (no purchase id) — the list's page, its listing's slug
    poster = FakePoster({"event": "result", "sale": {"found": True, "via": "order page", "order_id": "481100000002",
                                                     "status_text": "delivered_pending_feedback / DELIVERED"}})
    moncler = a_sale(id="s_006008780110", marketplace="depop", order_id=None, item_id="i_261109_b522ca",
                     listing_id="tetianasorokinj-moncler-down-snowsuit-fur-trim-hood-bd9b", listing_url=None)
    got = run(orders.read_extension_sale(poster, "depop", moncler, db=db))
    assert got["status"] == "delivered" and got["order_id"] == "481100000002"
    mode, payload = poster.jobs[0]
    assert payload["orders_url"] == "https://www.depop.com/sellinghub/sold-items/"
    assert payload["sale"]["slug"] == "tetianasorokinj-moncler-down-snowsuit-fur-trim-hood-bd9b"
    assert orders.sale_page("depop", a_sale(order_id="481041624213")) == \
        "https://www.depop.com/sellinghub/sold-items/481041624213/"


def test_a_sign_in_page_stops_the_read_by_the_sites_own_rules(db):
    poster = FakePoster({"event": "error", "stage": "open", "page": "login", "message": "login page"})
    with pytest.raises(orders.Stopped):
        run(orders.read_extension_sale(poster, "vinted", a_sale(), db=db))


# ---------------------------------------------------------------- what she and thrift-api see

def test_the_table_she_is_sent(db, api, posted):
    salestatus.request_all(db, ["vinted"], NOW)

    async def read(sale):
        return {"status_text": "Order shipped", "via": "transaction", "found": True}

    run(salestatus.turn(None, db, "vinted", read, NOW, pace=0))
    text = salestatus.table_text(salestatus.table(db, NOW))
    assert text.splitlines()[0] == "📦 Every open sale, its status read on its own site (1):"
    assert text.splitlines()[1] == "1. Vinted · Birkenstock Rio Kids Sandals Silver & White… · sold Nov 28 · ship by Dec 7"
    assert text.splitlines()[2].startswith("    shipped — read ") and text.endswith("Vinted, the sale's own page")
    assert salestatus.table_text([]) == "📦 Open sales: none — nothing waits to ship."


def test_the_heartbeat_names_each_sites_orders_read_and_its_per_sale_reads(db):
    orders.failing(db, "vinted", "RuntimeError: 404", NOW)
    part = salestatus.beat(db)
    assert set(part) == {"poshmark", "depop", "vinted"}
    assert part["vinted"]["fails"] == 1 and part["vinted"]["since"] and part["vinted"]["ok_at"] is None
    assert part["poshmark"]["fails"] == 0
