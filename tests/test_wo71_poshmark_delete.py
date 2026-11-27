"""WO71 — Poshmark's Delete Listing for the 30-day relist (post/poshmark.py `delete_listing`, relistsites.Poshmark),
on a stand-in edit page in a real headless Chrome. What Poshmark's own dialog looks like is NOT known here — the
practice run records it on the live site; this proves the mechanics around whatever it records: a practice run opens
the dialog, records its buttons, presses Cancel and deletes nothing; a real delete presses the ONE recorded button
ONCE and only when the dialog shows exactly the recorded buttons — else Cancel, and nothing is deleted."""
import asyncio
from urllib.parse import urlparse

import pytest
from test_poshmark_form import BASE, LISTING_ID, URL, chrome, posh, run  # noqa: F401 — the fixtures

from thrift_agent import relistsites as rs
from thrift_agent.post import poshmark

BUTTONS = ('<button data-et-name="cancel" onclick="closeIt()">Cancel</button>'
           '<button data-et-name="yes" onclick="del()">Yes</button>')
PAGE = """<html><body><h1>Edit Listing</h1>
<input type="text" data-vv-name="title" value="J. Crew Wide Leg Pants">
%(link)s
<button data-et-name="update">Update</button>
<div data-test="modal-container" class="modal" id="share" style="display:none"><button data-et-name="list">List This Item</button></div>
<div data-test="modal-container" class="modal simple-modal" id="confirm" style="display:none">
  <div data-test="modal-body" class="modal__body">Are you sure you want to delete this listing?</div>
  <div data-test="modal-footer" class="modal__footer">%(buttons)s</div>
</div>
<script>
  function ask() { %(ask)s }
  function closeIt() { document.getElementById('confirm').style.display = 'none'; }
  function del() { fetch('/api/delete').then(() => { location.href = '/closet/closet'; }); }
</script></body></html>"""
LINK = '<a data-et-name="delete" onclick="ask()">Delete Listing</a>'
OPEN = "document.getElementById('confirm').style.display = 'block';"
WINDOW = {"text": "Are you sure you want to delete this listing? CancelYes", "buttons": ["Cancel", "Yes"]}


class DeleteSite:
    """The edit page with its Delete Listing; every delete that reached the site counted."""

    def __init__(self, buttons=BUTTONS, ask=OPEN, link=LINK, status=200):
        self.buttons, self.ask, self.link, self.status, self.deletes, self.asked = buttons, ask, link, status, 0, []

    async def handle(self, route):
        url = route.request.url
        path = urlparse(url).path
        self.asked.append(path)
        if not url.startswith(BASE + "/"):
            await route.abort()
        elif path == f"/edit-listing/{LISTING_ID}":
            body = PAGE % {"buttons": self.buttons, "ask": self.ask, "link": self.link}
            await route.fulfill(status=self.status, content_type="text/html; charset=utf-8", body=body)
        elif path == "/api/delete":
            self.deletes += 1
            await route.fulfill(status=204, body="")
        else:
            await route.fulfill(status=200, content_type="text/html", body="<html><body>closet</body></html>")


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(poshmark, "UPDATE_TIMEOUT_MS", 2500)


def test_a_practice_run_records_the_dialog_presses_cancel_and_deletes_nothing(chrome, posh, tmp_path):
    site = DeleteSite()
    out = run(chrome, site, lambda ctx: posh.delete_listing(ctx, URL, practice=True, shots=tmp_path))
    assert out["window"] == WINDOW and out["closed"] is True and out["pressed"] is False and site.deletes == 0
    assert rs.confirm_button(out["window"]) == "Yes" and rs.practice_ok(out["window"], out["closed"], True) == (True, None)
    assert list(tmp_path.glob(f"{LISTING_ID}-poshmark-*-delete-practice.png"))      # the dialog's picture is kept


def test_a_real_delete_presses_the_recorded_button_once(chrome, posh, tmp_path):
    site = DeleteSite()
    out = run(chrome, site, lambda ctx: posh.delete_listing(ctx, URL, expect=WINDOW, confirm_text="Yes", shots=tmp_path))
    assert out["pressed"] is True and site.deletes == 1 and not out.get("dialog_differs")
    assert site.asked.count("/api/delete") == 1 and "/closet/closet" in site.asked


@pytest.mark.parametrize("buttons", [
    BUTTONS + '<button onclick="del()">Delete and relist</button>',                 # a third button
    '<button onclick="closeIt()">Cancel</button><button onclick="del()">Delete</button>',    # another wording
])
def test_a_dialog_that_is_not_the_recorded_one_is_cancelled_and_nothing_is_deleted(chrome, posh, tmp_path, buttons):
    site = DeleteSite(buttons=buttons)
    out = run(chrome, site, lambda ctx: posh.delete_listing(ctx, URL, expect=WINDOW, confirm_text="Yes", shots=tmp_path))
    assert out["dialog_differs"] is True and out["pressed"] is False and out["closed"] is True and site.deletes == 0
    assert "the practice run recorded ['Cancel', 'Yes']" in out["error"]


def test_a_real_delete_without_a_record_presses_nothing(chrome, posh, tmp_path):
    site = DeleteSite()
    out = run(chrome, site, lambda ctx: posh.delete_listing(ctx, URL, shots=tmp_path))
    assert out["dialog_differs"] is True and out["pressed"] is False and site.deletes == 0


def test_no_dialog_no_delete_link_and_a_listing_already_gone_are_said_as_they_are(chrome, posh, tmp_path):
    no_dialog = DeleteSite(ask="/* nothing opens */")
    out = run(chrome, no_dialog, lambda ctx: posh.delete_listing(ctx, URL, practice=True, shots=tmp_path))
    assert out["no_dialog"] is True and out["error"] == "no dialog came up after Delete Listing" and out["window"] == {}
    assert rs.practice_ok(out["window"], out["closed"], True) == (False, "no dialog came up")
    no_link = DeleteSite(link="")
    out = run(chrome, no_link, lambda ctx: posh.delete_listing(ctx, URL, practice=True, shots=tmp_path))
    assert out["error"] == "no Delete Listing on the edit page" and no_link.deletes == 0
    gone = DeleteSite(status=404)
    out = run(chrome, gone, lambda ctx: posh.delete_listing(ctx, URL, expect=WINDOW, confirm_text="Yes", shots=tmp_path))
    assert out["gone"] is True and out["pressed"] is False and gone.deletes == 0


def test_the_adapter_practises_then_deletes_and_reads_poshmarks_own_page(chrome, posh, tmp_path, monkeypatch):
    """relistsites.Poshmark: the practice run passes only with the listing still live after; the delete counts only
    once Poshmark's public page is gone; a record without ONE delete button presses nothing."""
    site = DeleteSite()
    live = {"title": "J. Crew Wide Leg Pants", "inventory": {"status": "available"}}
    monkeypatch.setattr(rs, "posh_details", lambda url: {"gone": True} if site.deletes else dict(live))
    adapter, listing = rs.Poshmark(), {"url": URL, "item_id": "i_1"}
    got = run(chrome, site, lambda ctx: adapter.practice(None, None, posh, ctx, listing, tmp_path))
    assert got["ok"] is True and got["window"] == WINDOW and site.deletes == 0
    bad = run(chrome, site, lambda ctx: adapter.delete(None, None, posh, ctx, listing, {"window": {"buttons": ["Yes"]}},
                                                        tmp_path))
    assert bad["dialog_differs"] is True and site.deletes == 0          # its buttons aren't the recorded ones
    none = asyncio.new_event_loop().run_until_complete(adapter.delete(None, None, posh, None, listing, {}, tmp_path))
    assert none == {"gone": False, "dialog_differs": True, "error": "no recorded delete button"}
    done = run(chrome, site, lambda ctx: adapter.delete(None, None, posh, ctx, listing, {"window": WINDOW}, tmp_path))
    assert done == {"gone": True} and site.deletes == 1
