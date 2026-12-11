"""WO74 §8 (the owner's decisions, 2026-12-11) on thrift-api, while the Mac stays off:
1e  Depop's sale email of Nov 17 on ("You've made a sale on Depop! …", the item under "Sale details") is parsed;
2a  Poshmark's ship-by is 2 days;
2b  Poshmark's "Final notice" and Depop's "Last chance to ship" are one loud line at once (Depop's was a CANCELLED);
2c  every morning, a line for each Poshmark order past its ship-by, until it ships;
3   the 90-day Poshmark cancellation meter on the 9 PM line and on each Poshmark cancellation;
1c  a sale the Mac can't take down now is told to the group at once, each listing's edit page with it;
1d  sold on Poshmark AND elsewhere: ship the Poshmark order, cancel the other;
7a  her own listings' sales get all of it;
7b  the account emails are kept (90 days) and said privately;
§9  the evening list of items sold elsewhere whose Poshmark listing the restriction only hid.
The emails are made-up copies of the real shapes (private/evidence/wo74/api/texts_depop): no real title or name."""
import json
from datetime import datetime, timedelta

import pytest
from apitools import IDS, ITEM, NOW, TITLE, URLS, email, followup, posh_sale, seed, texts, utc, vinted_sale

from thrift_api import cancelmeter, core, emails, poshhidden, timers, watch

DEPOP_NEW_SUBJECT = "You’ve made a sale on Depop! Here’s your USPS shipping label for @buyer2"
DEPOP_NEW_TEXT = ("Here’s what happens next.\n\n96\nDepop - buy, sell, discover unique fashion\n\nYou’ve made a sale!\n\n"
                  "Now it’s time to ship – here’s your prepaid shipping label.\n\nThe faster you ship, the faster you "
                  "get paid!\n\nQR code for your shipping\nlabel\n\nSale details\n\n\n\n\n\nLacoste Tee White size...\n"
                  "Lacoste Tee White size...\n  Size:\nM\n\n$35.00\n\n\nShip to\n[address]\n[address]\n\nPayment details\n"
                  "\nItem price\n$35.00\n\nPayment processing fee (?\n)\n−$1.17\n\nBuyer [buyer] for shipping\n\n"
                  "What you’ll receive\n$33.83\n\nMost sellers ship in 3 days — if you take\ntoo long to ship, your sale "
                  "could be\ncanceled.")
DEPOP_LAST_CHANCE = ("Last chance to ship before your sale is canceled!",
                     "Ship your order today.\n\nLast chance to ship!\nYour sale will be canceled tomorrow if you don’t "
                     "ship today.\n\nOrder details\n\nimage\n\nLacoste Tee White size...\n Size:\nM\n$35.00\n\n"
                     "Drop it off before\nFri,\nOct\n9 or the order will be canceled")
POSH_FINAL = ('Final notice for your Poshmark sale,"Lacoste Tee White size M"',
              "Your buyer is still waiting for this order. Ship it today or the order may be canceled.")
GONE = "gone from Poshmark (its own data: its listing page answers 404) — not relisted"
LATE_HEAD = ("🚨 Not shipped yet on Poshmark — please ship today. Poshmark restricts the account for an unshipped or "
             "cancelled order:")
HERS = "Sequin Burgundy Pants Loft size 8"
HERS_ORDER = "6b04bf01aa11bb22cc33dd44"


@pytest.fixture
def live(db, monkeypatch):
    monkeypatch.setenv("SALES_MODE", "live")
    core.put_setting(db, "go_live_at", "2026-10-01T00:00:00+00:00")


def ny(month: int, day: int, h: int, m: int = 0) -> datetime:
    """A New York time in October / November 2026 as UTC (EDT until Nov 1, EST after)."""
    offset = 4 if (month, day) < (11, 1) else 5
    return utc(2026, month, day, h, m) + timedelta(hours=offset)


def her_sale(message_id: str = "posh-hers") -> dict:
    """A sale of her own hand listing (no item of ours): its address and title are none of the agent's. An hour after
    ours (Thu Oct 8, 11:05 AM)."""
    return posh_sale(message_id=message_id, title=HERS, url=None, order=HERS_ORDER, date="2026-10-08T15:05:00.000Z")


# --- 1e: Depop's new sale email -------------------------------------------------------------------------------------

def test_depops_new_sale_email_is_a_sale_with_its_title_and_price():
    assert emails.classify("depop", DEPOP_NEW_SUBJECT, DEPOP_NEW_TEXT) == "SALE"
    facts = emails.parse("depop", "SALE", DEPOP_NEW_SUBJECT, DEPOP_NEW_TEXT, NOW)
    assert (facts["title"], facts["price"]) == ("Lacoste Tee White size…", 35.0)


def test_depops_new_sale_email_takes_the_item_down_elsewhere(db, live, sent):
    seed(db)
    out = core.process_email(db, email("depop", DEPOP_NEW_SUBJECT, DEPOP_NEW_TEXT, "depop-new-1"), NOW)
    assert (out["status"], out["item_id"], out["sale_status"]) == ("matched", ITEM, "delisting")
    assert [t["marketplace"] for t in db.query("SELECT marketplace FROM delist_tasks ORDER BY marketplace")] == \
        ["poshmark", "vinted"]
    assert texts(sent, "group")[0] == "💰 Sold on Depop: Lacoste Tee White size M — $35. Ship by Tue Oct 13."


# --- 2a / 2b: Poshmark's 2 days; the last warnings -----------------------------------------------------------------

def test_a_poshmark_sale_ships_in_2_days(db, live, sent):
    seed(db)
    out = core.process_email(db, posh_sale(), NOW)
    assert out["ship_by"] == "2026-10-10"
    assert texts(sent, "group")[0] == "💰 Sold on Poshmark: Lacoste Tee White size M — $35. Ship by Sat Oct 10."


def test_poshmarks_final_notice_is_one_loud_line_in_the_group_and_privately(db, live, sent):
    seed(db)
    core.process_email(db, posh_sale(), NOW)
    sent.clear()
    out = core.process_email(db, email("poshmark", *POSH_FINAL, "posh-final-1"), NOW + timedelta(days=6))
    assert (out["kind"], out["status"]) == ("FINAL_NOTICE", "matched")
    line = ("🚨 Poshmark's FINAL NOTICE: Lacoste Tee White size M — ship it today, or Poshmark cancels it and restricts "
            "the account.")
    assert texts(sent, "group") == [line]
    assert texts(sent, "ops") == [f"{line} (an agent item, sold Thu Oct 8, ship-by Sat Oct 10)"]
    row = db.one("SELECT kind, raw_text FROM email_events WHERE message_id = 'posh-final-1'")
    assert row["kind"] == "FINAL_NOTICE" and "Ship it today" in row["raw_text"]       # 7b: its text is kept


def test_her_own_listings_final_notice_is_said_the_same(db, live, sent):
    """7a: all four unshipped and cancelled Poshmark orders were her own listings."""
    seed(db)
    assert core.process_email(db, her_sale(), NOW)["sale_status"] == "unmatched"
    sent.clear()
    subject = f'Final notice for your Poshmark sale,"{HERS}"'
    core.process_email(db, email("poshmark", subject, "Ship it today.", "posh-final-2"), NOW + timedelta(days=7))
    assert texts(sent, "group") == [f"🚨 Poshmark's FINAL NOTICE: {HERS} — ship it today, or Poshmark cancels it and "
                                    "restricts the account."]
    assert texts(sent, "ops")[0].endswith("(her own listing, sold Thu Oct 8, ship-by Sat Oct 10)")


def test_depops_last_chance_is_a_warning_never_the_cancellation(db, live, sent):
    """It was filed as CANCELLED: a sale it matched would have been cancelled — and its item relisted everywhere."""
    seed(db)
    sale_id = core.process_email(db, email("depop", DEPOP_NEW_SUBJECT, DEPOP_NEW_TEXT, "depop-new-1"), NOW)["sale_id"]
    sent.clear()
    out = core.process_email(db, email("depop", *DEPOP_LAST_CHANCE, "depop-last-1"), NOW + timedelta(days=4))
    assert (out["kind"], out["status"], out["sale_id"]) == ("FINAL_NOTICE", "matched", sale_id)
    assert db.one("SELECT status, relist FROM sales WHERE id = ?", (sale_id,)) == {"status": "delisting", "relist": None}
    assert texts(sent, "group") == ["🚨 Depop's LAST CHANCE: Lacoste Tee White size… — ship it today, or Depop cancels "
                                    "the sale."]


def test_a_final_notice_read_late_is_said_privately_only(db, live, sent):
    seed(db)
    core._insert_event(db, {"message_id": "posh-final-old", "thread_id": None, "marketplace": "poshmark",
                            "kind": "OTHER", "subject": POSH_FINAL[0], "received_at": (NOW - timedelta(days=1)).isoformat(),
                            "parsed_json": None, "raw_text": None}, "ignored", NOW)
    assert timers.every_15_min(db, NOW)["reclassified"] == 1
    assert not [t for t in texts(sent, "group") if "FINAL NOTICE" in t]
    assert [t for t in texts(sent, "ops") if "FINAL NOTICE" in t and "read late" in t]


# --- 2c / 7a: every morning until shipped ----------------------------------------------------------------------------

def test_every_morning_a_line_for_each_poshmark_order_past_its_ship_by_until_it_ships(db, live, sent):
    seed(db)
    core.process_email(db, posh_sale(), NOW)                       # ours: due Sat Oct 10
    core.process_email(db, her_sale(), NOW)                        # hers (7a): due Sat Oct 10 too
    sent.clear()

    def morning_lines() -> list[str]:
        return [t for t in texts(sent, "group") if t.startswith("🚨 Not shipped")]

    assert timers.poshmark_unshipped(db, ny(10, 10, 9), "live") == 0          # the ship-by day itself: not late yet
    assert timers.poshmark_unshipped(db, ny(10, 11, 8, 59), "live") == 0      # before 9 AM
    assert timers.poshmark_unshipped(db, ny(10, 11, 9), "live") == 2
    assert morning_lines() == [f"{LATE_HEAD}\n• {TITLE} — sold Thu Oct 8, due Sat Oct 10 (1 day late)"
                               f"\n• {HERS} — sold Thu Oct 8, due Sat Oct 10 (1 day late)"]
    assert timers.poshmark_unshipped(db, ny(10, 11, 15), "live") == 0         # once a day
    core.process_email(db, followup("poshmark", "SHIPPED", "posh-ship-1", order="6702bb11cc22dd33ee44ff55"),
                       ny(10, 11, 18))
    assert timers.poshmark_unshipped(db, ny(10, 12, 9), "live") == 1          # the next morning: hers only
    assert morning_lines()[-1] == f"{LATE_HEAD}\n• {HERS} — sold Thu Oct 8, due Sat Oct 10 (2 days late)"


def test_a_handed_over_or_cancelled_order_is_not_in_the_morning_line(db, live, sent):
    seed(db)
    sale_id = core.process_email(db, her_sale(), NOW)["sale_id"]
    db.execute("UPDATE sales SET status_seen = 'awaiting_scan' WHERE id = ?", (sale_id,))
    assert timers.poshmark_unshipped(db, ny(10, 11, 9), "live") == 0
    db.execute("UPDATE sales SET status_seen = NULL, status = 'cancelled' WHERE id = ?", (sale_id,))
    assert timers.poshmark_unshipped(db, ny(10, 12, 9), "live") == 0


# --- 3: the cancellation meter ----------------------------------------------------------------------------------------

def posh_order(db, n: int, sold: datetime, cancelled: datetime | None = None) -> None:
    db.execute("INSERT INTO sales (id, marketplace, title_seen, price, order_id, sold_at, ship_by, ship_by_source, "
               "status, created_at, cancelled_at) VALUES (?, 'poshmark', ?, 20, ?, ?, ?, 'rule', ?, ?, ?)",
               (f"s_{n}", f"Item {n}", f"{n:024x}", sold.isoformat(), sold.date().isoformat(),
                "cancelled" if cancelled else "done", sold.isoformat(), cancelled.isoformat() if cancelled else None))


def test_the_meter_counts_orders_by_sale_day_and_cancellations_by_cancel_day(db):
    """Her Dec 7: 32 orders sold in the 90 days, 4 cancelled (the last that evening) → 12.5%, over 3% until the
    last cancellation ages out, Sun Mar 7."""
    now = ny(11, 30, 21) + timedelta(days=7)                                   # Mon Dec 7, 9 PM
    for n in range(28):
        posh_order(db, n, now - timedelta(days=2 + 3 * n))
    posh_order(db, 28, now - timedelta(days=60), cancelled=now - timedelta(days=50))
    posh_order(db, 29, now - timedelta(days=45), cancelled=now - timedelta(days=40))
    posh_order(db, 30, now - timedelta(days=37), cancelled=now - timedelta(days=29))
    posh_order(db, 31, now - timedelta(days=14), cancelled=now - timedelta(minutes=30))
    posh_order(db, 99, now - timedelta(days=200))                              # long ago: not in the window
    m = cancelmeter.poshmark(db, now)
    assert (m["orders"], m["cancelled"], str(m["until"])) == (32, 4, "2027-03-07")
    assert cancelmeter.line(m) == "🔴 Poshmark cancellations, last 90 days: 4 of 32 orders (12.5%) — over 3% until ~Sun Mar 7"


def test_the_meter_reads_a_swept_order_no_sale_holds_and_a_cancellation_seen_by_the_sweep(db):
    now = ny(10, 20, 21)
    posh_order(db, 1, now - timedelta(days=10))
    db.execute("INSERT INTO orders (marketplace, order_id, sale_id, sold_at, status, seen_json, last_seen, first_seen) "
               "VALUES ('poshmark', 'o-old', NULL, ?, 'cancelled', ?, ?, ?)",
               ((now - timedelta(days=95)).isoformat(), json.dumps({"cancelled": (now - timedelta(days=5)).isoformat()}),
                now.isoformat(), now.isoformat()))
    m = cancelmeter.poshmark(db, now)
    assert (m["orders"], m["cancelled"]) == (1, 1)              # sold before the window, cancelled (first seen) in it


def test_green_under_2_percent_and_no_until_at_3_or_under(db):
    now = ny(10, 20, 21)
    for n in range(60):
        posh_order(db, n, now - timedelta(days=1 + n))
    posh_order(db, 60, now - timedelta(days=3), cancelled=now - timedelta(days=2))
    m = cancelmeter.poshmark(db, now)
    assert cancelmeter.line(m) == "🟢 Poshmark cancellations, last 90 days: 1 of 61 orders (1.6%)"


def test_the_9_pm_line_ends_with_the_meter(db, live, sent):
    posh_order(db, 1, NOW - timedelta(days=3), cancelled=NOW - timedelta(days=1))
    line = watch.evening_line(db, ny(10, 8, 21, 5))
    # cancelled Wed Oct 7, 11 AM: it leaves the 90 days on Tue Jan 5, 10 AM
    assert line.endswith("\n🔴 Poshmark cancellations, last 90 days: 1 of 1 order (100%) — over 3% until ~Tue Jan 5")


def test_a_poshmark_cancellation_says_the_meter_at_once(db, live, sent):
    seed(db)
    core.process_email(db, her_sale(), NOW)
    sent.clear()
    cancel = (f'Please do not ship: "{HERS}" for @buyer3 was canceled',
              f"We wanted to let you know that order # {HERS_ORDER} for \"{HERS}\" was canceled.")
    later = NOW + timedelta(days=3)                               # Sun Oct 11, 11 AM
    core.process_email(db, email("poshmark", *cancel, "posh-cancel-1", date=later.isoformat()), later)
    assert texts(sent, "group") == [f"↩️ {HERS}'s sale on Poshmark was cancelled.\n🔴 Poshmark cancellations, last 90 "
                                    "days: 1 of 1 order (100%) — over 3% until ~Sat Jan 9"]
    assert db.one("SELECT cancelled_at FROM sales WHERE marketplace = 'poshmark'")["cancelled_at"].startswith(
        "2026-10-11T15:00")                                       # the email's time


# --- 1c: the Mac can't, she can ----------------------------------------------------------------------------------------

AFTERNOON = ny(10, 8, 16)                                          # Thu Oct 8, 4 PM: outside the quiet hours
BY_HAND_LINKS = (f"Poshmark (Not for Sale): https://poshmark.com/edit-listing/{IDS['poshmark']}\n"
                 f"Vinted (Hide): https://www.vinted.com/items/{IDS['vinted']}/edit")


def vinted_then(db, at: datetime) -> dict:
    return core.process_email(db, vinted_sale(date=at.isoformat()), at)


def test_a_sale_while_the_mac_is_closed_is_told_at_once_with_each_edit_page(db, live, sent):
    seed(db, sites=("poshmark", "depop", "vinted"))
    core.heartbeat(db, "mac", {}, AFTERNOON - timedelta(minutes=40))
    out = core.process_email(db, core_depop(AFTERNOON), AFTERNOON)
    assert out["sale_status"] == "delisting"
    assert texts(sent, "group")[1] == ("⚠️ The Mac is closed or off — take Lacoste Tee White size M down by hand now:\n"
                                       + BY_HAND_LINKS)
    assert timers.every_15_min(db, AFTERNOON + timedelta(hours=3))["late_takedowns"] == []   # never twice
    assert len(texts(sent, "group")) == 2


def core_depop(at: datetime) -> dict:
    from apitools import depop_sale
    return depop_sale(date=at.isoformat())


def test_a_sale_while_the_mac_beats_waits_for_it(db, live, sent):
    seed(db)
    core.heartbeat(db, "mac", {}, AFTERNOON - timedelta(minutes=5))
    core.process_email(db, core_depop(AFTERNOON), AFTERNOON)
    assert len(texts(sent, "group")) == 1                                       # the 💰 line only
    assert timers.every_15_min(db, AFTERNOON + timedelta(hours=2, minutes=5))["late_takedowns"]   # the old net stays


def test_its_lid_closed_is_said_as_such(db, live, sent):
    seed(db)
    core.heartbeat(db, "mac", {"lid": "closed"}, AFTERNOON - timedelta(minutes=2))
    core.process_email(db, core_depop(AFTERNOON), AFTERNOON)
    assert texts(sent, "group")[1].startswith("⚠️ The Mac's lid is closed — take Lacoste Tee White size M down")


def test_in_the_quiet_hours_poshmark_is_left_to_the_macs_quiet_job(db, live, sent):
    """1b: the Mac takes Poshmark down in the quiet hours (its job's own heartbeat says so) — the line names the rest."""
    seed(db)
    morning = ny(10, 8, 10)
    core.heartbeat(db, "mac", {}, ny(10, 8, 8, 20))
    core.heartbeat(db, "mac-quiet", {"takedown_sites": ["poshmark"], "lid": "open"}, morning - timedelta(minutes=2))
    core.process_email(db, core_depop(morning), morning)
    assert texts(sent, "group")[1] == ("⚠️ The Mac is in its quiet hours until 2:00 PM — take Lacoste Tee White size M "
                                       f"down by hand now:\nVinted (Hide): https://www.vinted.com/items/{IDS['vinted']}"
                                       "/edit")


def test_her_quiet_job_silent_means_everything_by_hand(db, live, sent):
    seed(db)
    morning = ny(10, 8, 10)
    core.heartbeat(db, "mac", {}, ny(10, 8, 8, 20))
    core.heartbeat(db, "mac-quiet", {"takedown_sites": ["poshmark"], "lid": "open"}, morning - timedelta(minutes=20))
    core.process_email(db, core_depop(morning), morning)
    assert texts(sent, "group")[1].endswith(BY_HAND_LINKS)


def test_edit_links_need_the_listings_own_id():
    assert core.edit_link("poshmark", URLS["poshmark"], None) == f"https://poshmark.com/edit-listing/{IDS['poshmark']}"
    assert core.edit_link("depop", URLS["depop"], IDS["depop"]) == f"https://www.depop.com/products/edit/{IDS['depop']}/"
    assert core.edit_link("vinted", URLS["vinted"], None) == f"https://www.vinted.com/items/{IDS['vinted']}/edit"
    assert core.edit_link("poshmark", None, "not-an-id") is None


# --- 1d: sold on Poshmark and elsewhere --------------------------------------------------------------------------------

def test_sold_twice_with_poshmark_keeps_the_poshmark_order_whichever_came_first(db, live, sent):
    seed(db)
    vinted_then(db, NOW)
    sent.clear()
    core.process_email(db, posh_sale(), NOW + timedelta(minutes=30))
    assert texts(sent, "group")[-1] == ("⚠️ Sold twice: Lacoste Tee White size M sold on Vinted and Poshmark. Ship the "
                                        "Poshmark order and cancel the Vinted one in its app — a cancelled Poshmark "
                                        "order can restrict her account.")


# --- 7b: the account emails ------------------------------------------------------------------------------------------

def test_an_account_email_is_kept_and_said_privately(db, live, sent):
    out = core.process_email(db, email("poshmark", "Account restricted for 3 days",
                                       "Your account is restricted for 3 days because of unshipped orders.",
                                       "posh-acct-1"), NOW)
    assert (out["kind"], out["status"]) == ("ACCOUNT", "parsed")
    assert texts(sent) == ["📧 Poshmark account email: “Account restricted for 3 days” (Thu Oct 8, 10:05 AM EDT) — "
                           "its text is kept 90 days."]
    assert "unshipped orders" in db.one("SELECT raw_text FROM email_events WHERE message_id = 'posh-acct-1'")["raw_text"]


@pytest.mark.parametrize("subject", ["Action Required: Reinstate your Poshmark account",
                                     "Your account @hershop on Poshmark has been reinstated",
                                     "Your listing has been removed"])
def test_reinstatement_and_removal_are_account_emails(subject):
    assert emails.classify("poshmark", subject, "") == "ACCOUNT"


@pytest.mark.parametrize("subject", ["We've Updated Our Terms of Service", "Update your password",
                                     "Your Poshmark Inventory Report", '"A" just sold to @x on Poshmark!'])
def test_the_rest_is_not(subject):
    assert emails.classify("poshmark", subject, "") != "ACCOUNT"


def test_an_account_emails_text_is_kept_90_days_a_sales_30(db, live, sent):
    seed(db)
    core.process_email(db, posh_sale(), NOW)
    core.process_email(db, email("poshmark", "Account restricted for 3 days", "the reason", "posh-acct-1"), NOW)
    texts_of = lambda: {r["kind"]: bool(r["raw_text"]) for r in db.query("SELECT kind, raw_text FROM email_events")}  # noqa: E731
    timers.daily(db, utc(2026, 11, 17, 8, 0))                     # 3 AM, 40 days on
    assert texts_of() == {"SALE": False, "ACCOUNT": True}
    timers.daily(db, utc(2027, 1, 16, 8, 0))                      # 100 days on
    assert texts_of() == {"SALE": False, "ACCOUNT": False}


def test_an_old_restriction_email_read_again_says_its_text_wasnt_kept(db, live, sent):
    core._insert_event(db, {"message_id": "posh-acct-old", "thread_id": None, "marketplace": "poshmark", "kind": "OTHER",
                            "subject": "Account restricted for 3 days", "received_at": (NOW - timedelta(days=1)).isoformat(),
                            "parsed_json": None, "raw_text": None}, "ignored", NOW)
    timers.every_15_min(db, NOW)
    assert texts(sent, "ops") == ["📧 Poshmark account email: “Account restricted for 3 days” (Wed Oct 7, 11:00 AM "
                                  "EDT) — its text wasn't kept (it came before this rule)."]


# --- §9: the evening list ---------------------------------------------------------------------------------------------

SINCE = ny(10, 7, 19, 31)                                          # the restriction began (test: Wed Oct 7, 7:31 PM)
EVENING = ny(10, 9, 19, 2)


def other_item(db, item_id: str, title: str, posh: dict | None = None) -> None:
    core.sync(db, {"items": [{"id": item_id, "title": title, "price": 20, "created_at": "2026-10-04T12:00:00+00:00",
                              "updated_at": "2026-10-04T12:00:00+00:00"}],
                   "listings": [{"item_id": item_id, "marketplace": "poshmark", "status": "posted",
                                 "url": f"https://poshmark.com/listing/x-{item_id[-6:]}aaaaaaaaaaaaaaaaaa",
                                 "listing_id": f"{item_id[-6:]}aaaaaaaaaaaaaaaaaa", "price": 20,
                                 "posted_at": "2026-10-05T12:00:00+00:00", "updated_at": "2026-10-05T12:00:00+00:00",
                                 **(posh or {})},
                                {"item_id": item_id, "marketplace": "depop", "status": "posted",
                                 "url": f"https://www.depop.com/products/shop-{item_id[-6:]}/", "price": 20,
                                 "posted_at": "2026-10-05T12:00:00+00:00", "updated_at": "2026-10-05T12:00:00+00:00"}]})


def depop_sold(db, item_id: str, at: datetime) -> str:
    out = core.mac_event(db, {"kind": "sold_found", "marketplace": "depop", "item_id": item_id, "price": 20,
                              "listing_url": f"https://www.depop.com/products/shop-{item_id[-6:]}/",
                              "sold_at": at.isoformat()}, at)
    return out["sale_id"]


@pytest.fixture
def episode(db):
    core.put_setting(db, poshhidden.EPISODE, json.dumps({"since": SINCE.isoformat(), "until": None}))


def test_the_evening_list_names_each_item_whose_poshmark_listing_is_only_hidden(db, live, sent, episode):
    other_item(db, "i_261001_aaa111", "Free People Cami")          # its take-down found it "gone already"
    other_item(db, "i_261001_bbb222", "Zara Shirt")                # taken down for real: not on the list
    other_item(db, "i_261001_ccc333", "Alo Hoodie",                # recorded gone during the restriction
               posh={"status": "delisted", "error": GONE, "updated_at": ny(10, 8, 2).isoformat()})
    a = depop_sold(db, "i_261001_aaa111", ny(10, 8, 15))
    b = depop_sold(db, "i_261001_bbb222", ny(10, 8, 16))
    depop_sold(db, "i_261001_ccc333", ny(10, 8, 17))
    task = {t["sale_id"]: t["id"] for t in db.query("SELECT id, sale_id FROM delist_tasks WHERE marketplace = 'poshmark'")}
    core.task_result(db, task[a], "not_found", now=ny(10, 8, 15, 5))
    core.task_result(db, task[b], "done", now=ny(10, 8, 16, 5))
    sent.clear()
    assert poshhidden.evening(db, ny(10, 9, 18, 30), "live")["sent"] is False             # before 7 PM
    assert poshhidden.evening(db, EVENING, "live") == {"sent": True, "items": 2}
    [line] = texts(sent, "ops")
    assert line.startswith("📋 Poshmark restricted since Wed Oct 7, 7:31 PM EDT. Sold elsewhere since then, but still "
                           "on Poshmark (hidden now, for sale again the moment it lifts) — take each off Poshmark first (2):")
    assert "• Free People Cami — sold on Depop Thu Oct 8, 3:00 PM EDT; its take-down found it \"gone already\"" in line
    assert "• Alo Hoodie — sold on Depop Thu Oct 8, 5:00 PM EDT; recorded gone during the restriction" in line
    assert "Zara Shirt" not in line
    assert poshhidden.evening(db, EVENING + timedelta(minutes=30), "live")["sent"] is False  # once a day


def test_an_empty_evening_says_none(db, live, sent, episode):
    assert poshhidden.evening(db, EVENING, "live") == {"sent": True, "items": 0}
    assert texts(sent, "ops") == ["📋 Poshmark restricted since Wed Oct 7, 7:31 PM EDT. Sold elsewhere since then and "
                                  "still on Poshmark: none."]


def test_the_list_stops_when_the_restriction_is_closed(db, live, sent):
    core.put_setting(db, poshhidden.EPISODE, json.dumps({"since": SINCE.isoformat(), "until": ny(10, 9, 12).isoformat()}))
    assert poshhidden.evening(db, EVENING, "live") == {"sent": False, "why": "no Poshmark restriction open"}
    core.put_setting(db, poshhidden.EPISODE, json.dumps({"since": SINCE.isoformat(), "until": None}))
    assert poshhidden.evening(db, SINCE + timedelta(days=poshhidden.MAX_DAYS + 1), "live")["sent"] is False
    assert sent == []


def test_health_says_whether_the_list_went_today(db, live, sent, episode):
    assert core.health(db, EVENING)["poshmark_hidden"] == {"open": True, "said_on": None, "since": SINCE.isoformat()}
    poshhidden.evening(db, EVENING, "live")
    assert core.health(db, EVENING)["poshmark_hidden"]["said_on"] == "2026-10-09"
