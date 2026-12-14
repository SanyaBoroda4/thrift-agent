"""Poshmark create-listing adapter.

Verified against the live form on 2026-09-29 (web, logged in, nothing saved) and against the DOM snapshot of the
first Mac dry-run on 2026-09-30 (the cover dialog, the dropdown component, the condition items, the curated style
tags, the collapsed SKU, the Cancel link and its "Save Draft" dialog): every SEL entry that is not in UNVERIFIED. The
form has few ARIA roles or labels, so the verified locators are its own hooks: data-vv-name (form fields), data-et-name
(tracked links and buttons), data-test, ids, placeholders and visible texts, plus, where nothing else exists, the BEM
classes of its menus (dropdown__link, dropdown__menu__item, ...).

Clicks are real Playwright clicks on the element Poshmark listens on. In the inspection a JS element.click() on a
subcategory <li> did NOT register, while clicking its inner <a> did, so a menu item is clicked through its inner <a>
when it has one (_click). Nothing here calls element.click() or dispatch_event().

Fill order: photos (then Poshmark's "Select a Covershot." dialog: its default crop, Apply), title, description,
category, subcategory, size, condition, brand, colors, style tags, the Listing Price dialog, SKU (behind "show
details"). read_back() reads every field back, including the text each closed dropdown shows, and Poster.post() diffs
it against expected() before anything else happens. Any other dialog after the upload fails the item with the evidence.

After Next (the Mac's review stage, 2026-10-02) the URL stays /create-listing and a "Share Listing" panel slides up
over the form: "‹ Back", the cover and title, a "Promote My Closet" toggle (Off; never touched), Pinterest and Facebook
"Connect Now" (never clicked) and button[data-et-name=list] "List This Item".

After List This Item (the first live listing, 2026-10-03) Poshmark goes to /closet/<user>?created_listing_id=<24 hex>,
then drops the query. The closet did not show the new listing yet 5 s later, so it is reloaded until it does
(_poll_closet). The listing's page is /listing/<slug>-<24 hex>: the slug is the title with everything but letters,
digits and spaces dropped and the words joined by "-" (48 of 48 closet listings: "Toddler size 7.5" -> "Toddler-size-75",
"One-Shoulder" -> "OneShoulder"); the id is a MongoDB ObjectId whose first 8 hex digits are its creation time (the
moment the create form opened, not the click).

UNVERIFIED (record on the Mac from the evidence in failed/shots):
  promote_toggle                the markup of the Promote My Closet toggle (asserted off before List; an unreadable
                                one stops the publish before the click)
  draft_saved                   where Save Draft lands
  captcha                       the wording of Poshmark's bot check
  availability_label            the word "Availability" on the edit page: only the probe's clue, never clicked
WO33's take-down (edit_url, availability, availability_option, update_listing) was recorded from the live edit page by
`thrift delist --verify` on 2026-10-08 without using it: [data-et-name=listingEditorAvailabilitySection]'s
[data-test=dropdown] (items "available,not_for_sale"), a.dropdown__link[data-et-on-name=availability]
[data-et-name=available|not_for_sale], button[data-et-name=update]; a[data-et-name=delete] is never touched.
The size menus' tabs and values are Poshmark's own catalog of the form (data/poshmark_catalog.json, WO25); a size is
selected only as a value of its tab's menu. The Brand field is optional on the form (its "Optional" label, 2026-09-30):
an item the owner calls unbranded leaves it empty.
submit() refuses to save a draft while draft_saved is UNVERIFIED. Publishing is decided by the caller: the poster loop
publishes only with poster.dry_run off and poster.autopublish_confirmed on (runner.run); the supervised publish
(`thrift poster --publish-first <item>`) sets `confirm`, so the owner types LIST at the Share Listing panel. Either way
List This Item is pressed exactly once, and everything after the click is recorded.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from playwright.async_api import BrowserContext, ElementHandle, Locator, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from thrift_agent import brands, heal, poshread, postcheck
from thrift_agent.post.base import (AccountBlocked, Cancelled, Contains, Mode, Poster, PosterError, Skipped, human_type,
                                    keep_evidence, settle)
from thrift_agent.post.fallback import closest_option, last_choice, matching, menu_size
from thrift_agent.schema import Render

# The condition menu's labels (verified). Poshmark has no "new without tags": unworn goes up as Like New. It has no
# "very good" either: the owner lists excellent as Like New (WO17: torn between Like New and Good, Like New). The
# shop never lists Fair: a fair reading goes up as Good (the pipeline already made it good and told the owner).
CONDITION_TO_POSH = {
    "NWT": "New With Tags (NWT)", "NWOT": "Like New", "like_new": "Like New",
    "excellent": "Like New", "good": "Good", "fair": "Good",
}
# Each condition item carries Poshmark's code (data-et-prop-content, the codes sold listings store) and shows its
# label over a one-line description, so it is clicked by the code and checked by the label.
CONDITION_CODES = {
    "NWT": "nwt", "NWOT": "uln", "like_new": "uln", "excellent": "uln", "good": "ug", "fair": "ug",
}
POSH_FAIR = ("Fair", "uf")       # recorded on the live form (2026-09-29); never selected: the shop doesn't list Fair
DEPARTMENTS = ("women", "men", "kids", "home", "pets", "electronics")    # a.dropdown__link[data-et-name=...]


def _num(n: float) -> str:
    return f"{n:g}"                                     # 7.0 -> "7", 7.5 -> "7.5"


def _kids_shoe_options() -> dict[str, tuple[str, str]]:
    """Our kids shoe label (brain/sizes.py, without its EU part) -> (Poshmark's group, number).

    Poshmark, Kids > Shoes (verified 2026-09-29), on the Girls and Boys tabs: Toddler 7.5-12, Little 12.5-13.5 and 1-3,
    Big 3.5-7, each button reading e.g. "7.5 (Toddler Girl)" / "7.5 (Toddler Boy)"; the Baby tab holds 0-7 (labels
    UNVERIFIED). Our labels (brain/sizes.py) use the same groups since WO10, except that 0-7C stays "Toddler" (what
    buyers search). The table also takes the labels of Renders made before WO10, when "Little Kid" was any C size above
    10 and "Big Kid" any Y size: a "Toddler" label is always a C size, "Little Kid" a C size from 10 up and a Y size
    below it, "Big Kid" a Y size."""
    out: dict[str, tuple[str, str]] = {}
    for half in range(0, 28):                           # C sizes 0 .. 13.5
        n = _num(half / 2)
        group = ("Baby" if half <= 14 else "Toddler" if half <= 24 else "Little", n)
        out[f"US Toddler {n}"] = group
        if half >= 20:
            out[f"US Little Kid {n}"] = group
    for half in range(2, 15):                           # Y sizes 1 .. 7
        n = _num(half / 2)
        out[f"US Big Kid {n}"] = out[f"US Little Kid {n}"] = ("Little" if half <= 6 else "Big", n)
    return out


KIDS_SIZE_OPTIONS = _kids_shoe_options()


@dataclass(frozen=True)
class SizeChoice:
    tab: str | None          # the size menu's tab: Standard, Plus, Girls, Boys, Baby
    button: str              # the size button's text; its id is "size-<text>"
    verified: bool           # tab and button from the live form or its catalog: a missing tab is noted, not fatal
    loose: bool = False      # also accept "<button> (...)": the Baby tab's labels are not recorded


_KIDS_LABEL = re.compile(r"\bUS (Toddler|Little Kid|Big Kid) (\d{1,2}(?:\.5)?)$")
_PLUS = re.compile(r"^[0-6]X$", re.I)
_BABY = re.compile(r"\bMonths?\b|^(?:Newborn|Preemie)$", re.I)    # "6 Months", "0-3 Months": the Baby tab (WO23)


def brand_shown(brand: str | None) -> str:
    """The brand as a shop sign writes it (titles.display_brand: "MNG (Mango)" → "Mango")."""
    from thrift_agent import titles
    return titles.display_brand(brand) if brand else ""


BRAND_LINE = "Brand: {brand}"     # WO59: the description's line when Poshmark's brand list lacks the brand


def with_brand_line(description: str, brand: str | None) -> str:
    """WO59: the description with ONE line "Brand: Mango" at its end — none when there is no brand or the text has the
    line already ("Brand: …" in any case)."""
    shown = brand_shown(brand)
    text = description or ""
    if not shown or re.search(r"(?im)^\s*brand\s*:", text):
        return text
    return f"{text.rstrip()}\n\n{BRAND_LINE.format(brand=shown)}" if text.strip() else BRAND_LINE.format(brand=shown)


NO_SUCH_SIZE = "no such size zq9"          # WO58: a value no option is — the size menu read without picking


def department_for(r: Render) -> str:
    """WO58: the Poshmark department for a render whose department Poshmark lacks ("Unisex", "Kids & Baby", "Dog"):
    by its words — kids, men, home, pets — else Women, the shop's own."""
    from thrift_agent import families
    words = f"{r.department} {r.category} {r.subcategory or ''} {r.title}".lower()
    if families.is_pet_item(f"{r.subcategory or ''} {r.title}".strip()):     # "dog coat", never "dog print dress"
        return "pets"
    for dept, pattern in (("kids", r"\b(kids?|girls?|boys?|baby|toddler|infant)\b"),
                          ("men", r"\b(men|mens|men's|male)\b"),
                          ("home", r"\b(home|kitchen|decor|bedding|bath)\b")):
        if re.search(pattern, words):
            return dept
    return "women"


def size_choice(r: Render) -> SizeChoice | None:
    """Which tab and which size button the Render's size is on Poshmark's size menu, or None without a size.

    WO25: a Render made since carries the size exactly as the form's catalog spells it, with its tab (size_tab /
    size_value, brain/sizes.poshmark_size: Women Standard / Plus / Petite / Juniors / Maternity, Men Standard / Big &
    Tall, Kids Baby / Girls / Boys) — that value is selected, nothing else. Older Renders: adults on the Standard tab,
    button = the US size; Plus sizes (1X..) on the Plus tab; kids on the Girls or Boys tab by kids_gender (unisex or
    unread under Girls), kids shoes through KIDS_SIZE_OPTIONS ("EU 24 / US Toddler 7.5" -> Girls / "7.5 (Toddler
    Girl)"), 0-7C and baby clothing on the Baby tab (the catalog's labels: "5", "3 Months")."""
    if r.size_value:
        return SizeChoice(r.size_tab, r.size_value, verified=True)
    size = (r.size or "").strip()
    if not size:
        return None
    if r.department == "Kids":
        g = "Boy" if r.kids_gender == "boys" else "Girl"
        m = _KIDS_LABEL.search(size) if r.category == "Shoes" else None
        if m and (opt := KIDS_SIZE_OPTIONS.get(f"US {m[1]} {m[2]}")):
            group, n = opt
            if group == "Baby":
                return SizeChoice("Baby", n, verified=True)          # the catalog: the Baby tab's shoe sizes are "0".."7"
            return SizeChoice(f"{g}s", f"{n} ({group} {g})", verified=True)
        if _BABY.search(size):                       # baby clothing sizes sit on the Baby tab (Poshmark's catalog)
            return SizeChoice("Baby", size, verified=True)
        return SizeChoice(f"{g}s", size, verified=True)
    if _PLUS.match(size):
        return SizeChoice("Plus", size.upper(), verified=False)
    return SizeChoice("Standard", size, verified=r.department == "Women" and r.category in ("Shoes", "Tops"))


_DONE = re.compile(r"^\s*done\s*$", re.I)
_DROPDOWN = 'xpath=ancestor-or-self::*[@data-test="dropdown"][1]'     # Poshmark's dropdown component
_COVER = '.image-edit-modal [data-test="modal-container"]:visible'  # the "Select a Covershot." dialog, when open

BRAND_EDITS_TEXT = "allowed to edit the brand on your listing"   # WO52 §0, recorded live 2026-11-01
SEL = {
    # ---- verified on the live form, 2026-09-29 ----
    "photo_input": lambda p: p.locator("input#img-file-input"),
    "title": lambda p: p.locator('input[data-vv-name="title"]'),
    "description": lambda p: p.locator('textarea[data-vv-name="description"]'),
    "category_open": lambda p: p.get_by_text("Select Category", exact=True).locator("visible=true"),
    # WO43: the edit page's category field shows the listing's current category, never "Select Category" (live
    # 2026-10-18: `selectedvalue="Shoes"` in `.listing-editor__category-container`; the department links are drawn
    # once it opens, as on the create form)
    "category_open_edit": lambda p: p.locator('.listing-editor__category-container [data-test="dropdown"] '
                                              '.dropdown__selector:visible'),
    "department": lambda p, et: p.locator(f'a.dropdown__link[data-et-name="{et}"]:visible'),
    "department_all": lambda p: p.locator('a[data-et-name="all"]:visible'),
    # The class sits on the <li> (the inspection) or on its <a> (the departments in the snapshot): either is fine.
    "category_items": lambda p: p.locator('.dropdown__menu__item:visible:not([data-et-name="all"])'),
    "subcategory_items": lambda p: p.locator('a.dropdown__link[data-et-name="sub_category"]:visible'),
    "size_open": lambda p: p.locator('[data-test="size"]'),
    "size_tabs": lambda p: p.locator("a.navigation--horizontal__link:visible"),
    "size_buttons": lambda p: p.locator("button.multi-size-selector__button:visible"),
    "size_done": lambda p: p.locator('button[data-et-name="apply"]:visible'),
    "condition_open": lambda p: p.get_by_text("Select Condition", exact=True).locator("visible=true"),
    "condition_option": lambda p, code: p.locator(
        f'[data-et-name="listing_condition"][data-et-prop-content="{code}"]:visible'),
    "brand": lambda p: p.get_by_placeholder("Enter the Brand/Designer"),
    # WO52 §0: the edit page's "You are allowed to edit the brand on your listing 3 times. Do you want to continue?"
    "brand_edit_warning": lambda p: p.locator("[data-test=modal-container]:visible"),
    "brand_options": lambda p: p.locator("ul.listing-editor__suggestions-list > li > .dropdown__link:visible"),
    "color_open": lambda p: p.get_by_text("Select up to 2 colors", exact=True).locator("visible=true"),
    "color_tiles": lambda p: p.locator("li.listing-editor__tile--color:visible"),
    "color_done": lambda p: p.locator('button[data-et-name="apply"]:visible').or_(p.get_by_role("button", name=_DONE)),
    "style_tag": lambda p: p.locator('input[data-vv-name="style-tag-input"]'),
    "tag_options": lambda p: p.locator(
        'ul.listing-editor__suggestions-list [data-et-on-name="style_tag"][data-et-element-type="button"]:visible'),
    "listing_price": lambda p: p.locator('input[data-vv-name="listingPrice"]'),
    "original_price": lambda p: p.locator('input[data-vv-name="originalPrice"]'),
    "price_dialog": lambda p: p.locator(".listing-price-suggestion-modal:visible"),
    "dialog_listing_price": lambda p: p.locator("input#listing-price-modal-listing-price-input"),
    "dialog_original_price": lambda p: p.locator("input#listing-price-modal-original-price-input"),
    "dialog_smart_sell": lambda d: d.locator("input[type=checkbox]"),
    "dialog_done": lambda d: d.get_by_role("button", name=_DONE),
    "sku": lambda p: p.locator('input[data-vv-name="sku"]'),
    "details_toggle": lambda p: p.locator("a.listing-editor-toggle-link").filter(
        has_text=re.compile(r"^\s*show details\s*$", re.I)),
    "next": lambda p: p.locator('button[data-et-name="next"]'),
    "save_draft": lambda p: p.locator('button[data-et-name="save_draft"]:visible'),
    "discard": lambda p: p.locator('button[data-et-name="discard"]:visible'),
    "restricted_banner": lambda p: p.get_by_text(re.compile("account is restricted", re.I)),   # verified Sep 2026
    "drafts_count": lambda p: p.locator('[data-et-name="draftsSection"] .listing-editor__promotion__count'),
    "dropdown_root": lambda anchor: anchor.locator(_DROPDOWN),
    # The cover dialog Poshmark opens after the upload (the Mac snapshot, 2026-09-30).
    "cover_dialog": lambda p: p.locator(_COVER),
    "cover_title": lambda d: d.get_by_text(re.compile(r"^\s*Select a Covershot\.?\s*$", re.I)),
    "cover_thumbs": lambda d: d.locator(".image-edit-modal__thumb"),
    "cover_selected": lambda thumb: thumb.locator("svg.icon-green-checkmark"),
    "cover_crop": lambda d: d.locator(".croppie-container"),
    "cover_apply": lambda d: d.locator('[data-test="modal-footer"] button[data-et-name="apply"]'),
    "cover_cancel": lambda d: d.locator('[data-test="modal-footer"] button[data-et-name="cancel"]'),   # WO45 f-up
    "any_dialog": lambda p: p.locator('[data-test="modal-container"]:visible, [role="dialog"]:visible'),
    # The form's photo tiles: 6 for 6 photos in the Mac's form stage (2026-10-02).
    "photo_thumbs": lambda p: p.locator('#imagePlaceholder img:visible, img[src^="blob:"]:visible'),
    "leave": lambda p: p.locator('a[data-et-name="discard"]:visible'),     # Cancel: opens "Save Draft" (Mac, 10-02)
    # The "Share Listing" panel after Next (the Mac's review stage, 2026-10-02).
    "share_panel": lambda p: p.locator('[data-test="modal-container"]:visible, [role="dialog"]:visible, '
                                       '.modal:visible').filter(has_text=re.compile("Share Listing")),
    "review_back": lambda p: SEL["share_panel"](p).get_by_text(re.compile(r"^\s*\u2039?\s*Back\s*$")),
    "list_item": lambda p: SEL["share_panel"](p).locator('button[data-et-name="list"]'),
    "share_connect": lambda p: p.locator('a[data-et-name="pn_v2_connect"], a[data-et-name="fb_connect"]'),  # never
    # The closet's listing tiles (the first live listing, 2026-10-03): a cover link a.tile__covershot
    # [data-et-name=listing][data-et-prop-listing_id=<id>] whose image alt is the title, and a title link whose first
    # line is the title; both href="/listing/<slug>-<id>".
    "closet_links": lambda p: p.locator('a[href*="/listing/"]'),
    # Values, not locators. The listing's path (fullmatch on the path): /listing/<slug>-<24 hex id>. The redirect after
    # List This Item: /closet/<user>?created_listing_id=<24 hex id>.
    "listing_url": re.compile(r"/listing/(?P<slug>[^/?#]+)-(?P<id>[0-9a-f]{24})"),
    "created_id": re.compile(r"[?&]created_listing_id=(?P<id>[0-9a-f]{24})(?![0-9a-f])"),
    # ---- UNVERIFIED: see the module docstring ----
    # WO33 take-downs (reversible: Availability "Not For Sale" on the listing's edit page, never a delete) — recorded
    # by `thrift delist --verify` (the page opened, the control found, a picture; nothing changed).
    "edit_url": "{base}/edit-listing/{id}",
    # WO33, recorded by `thrift delist --verify` on the live edit page (2026-10-08, nothing clicked): the Availability
    # section's Poshmark dropdown (items="available,not_for_sale"), its two options, and Update.
    "availability": lambda p: p.locator('[data-et-name="listingEditorAvailabilitySection"] [data-test="dropdown"]'),
    "availability_label": lambda p: p.get_by_text("Availability", exact=True),      # the probe's clue, never clicked
    "availability_option": lambda p, text: p.locator(
        'a.dropdown__link[data-et-on-name="availability"][data-et-name="%s"]'
        % ("available" if text == "For Sale" else "not_for_sale")),
    "update_listing": lambda p: p.locator('button[data-et-name="update"]'),
    # WO71 (the 30-day relist): the edit page's Delete Listing — a[data-et-name=delete], seen on the live edit page
    # since WO33 and never touched until now. What it opens is NOT recorded here: `delete_listing(practice=True)`
    # records the dialog it meets (its text and buttons) and presses Cancel; a real delete needs that record and
    # presses only when the dialog shows exactly those buttons (relistcycle's kv `relist_practice`).
    "delete_link": lambda p: p.locator('a[data-et-name="delete"], button[data-et-name="delete"]'),
    "delete_dialog": lambda p: p.locator('[data-test="modal-container"]:visible, [role="dialog"]:visible, '
                                         '.modal:visible'),
    "dialog_buttons": lambda d: d.locator("button:visible, a.btn:visible, a[role='button']:visible, "
                                          "a[data-et-name]:visible"),
    # WO40, from the UGG take-down's evidence (2026-10-16, three attempts): Update does NOT save — it slides up the Share
    # Listing panel (as WO37 saw for the cover); the edit is saved by that panel's List This Item, which on the edit
    # page carries data-et-prop-flow_type="edit" and the listing's own id. Pressed once, only when both are this edit's.
    "edit_save": lambda p, listing_id: SEL["share_panel"](p).locator(
        'button[data-et-name="list"][data-et-prop-flow_type="edit"][data-et-prop-listing_id="%s"]' % listing_id),
    # WO37, recorded by the read-only probe of the UGG Chestnut's edit page (2026-10-12; its cover dialog opened, then
    # Cancel): the filled photo tiles (the cover first, .large), each with an overlay [data-et-name=edit_photo] shown on
    # hover ("Edit Covershot" / "Edit Photo"); the dialog [data-test=modal-container] with the photo
    # (img.image-edit-modal__selected-image), "Replace Photo" = input[name=replaceImage] (.png .jpg .jpeg), Cancel / Apply
    # by data-et-name. No thumbnails to pick another photo from: the cover is changed by replacing it.
    "edit_tiles": lambda p: p.locator("div.listing-editor__images.listing-editor__image"),
    "edit_tile_photo": lambda tile: tile.locator("img.listing-editor__image"),
    "edit_tile_open": lambda tile: tile.locator('[data-et-name="edit_photo"]'),
    # WO45 §6 (from WO37's probe of the edit page, 2026-10-12): the empty tiles after the photos each hold a file input
    # (input.listing-editor__file-list) — files set on the first one add photos to the listing; UNVERIFIED until the
    # first photos dry run records it
    "edit_photo_input": lambda p: p.locator("input.listing-editor__file-list"),
    "photo_dialog": lambda p: p.locator('[data-test="modal-container"]').filter(
        has=p.locator('input[name="replaceImage"]')),
    "photo_dialog_image": lambda d: d.locator("img.image-edit-modal__selected-image"),
    "photo_dialog_file": lambda d: d.locator('input[name="replaceImage"]'),
    "photo_dialog_apply": lambda d: d.locator('[data-et-name="apply"]'),
    # WO37, the first dry run (2026-10-13): after the file is chosen the dialog shows its crop editor — croppie, a 3:4
    # frame (also in a plain photo's dialog: "Delete | Replace"), zoom slider, rotate — and the photo it had is gone
    "photo_dialog_crop": lambda d: d.locator(".croppie-container"),
    "promote_toggle": lambda panel: panel.locator('input[type="checkbox"]'),
    # WO45, recorded from the live panel (2026-10-18): one li.listing-editor__share__line-item per line — an h4 with
    # its name ("Promote My Closet"; a Posh Party: "Luxury Bags: … Posh Party") and [data-test=toggle] with its
    # checkbox [data-test=toggle-input]; Pinterest / Facebook lines carry Connect Now links instead
    "share_lines": lambda panel: panel.locator("li.listing-editor__share__line-item"),
    "share_line_toggle": lambda line: line.locator('[data-test="toggle"] input[type="checkbox"], '
                                                   'input[data-test="toggle-input"]'),
    "draft_saved": re.compile(r"/closet/|/listing/"),
    "captcha": lambda p: p.get_by_text(re.compile("captcha|verify you are human", re.I)),
}
AVAILABILITY_NEEDS = frozenset({"edit_url", "availability", "availability_option", "update_listing"})   # WO33
UNVERIFIED = frozenset({"promote_toggle", "draft_saved", "captcha", "availability_label"})
PUBLISH_NEEDS = frozenset({"list_item", "listing_url"})      # submit() publishes only once these are recorded
DRAFT_NEEDS = frozenset({"draft_saved"})

THUMB_TIMEOUT_MS = 90_000        # 16 photos over home Wi-Fi can take a while
THUMB_POLL_MS = 500
CHECKMARK_TIMEOUT_MS = 15_000    # WO45 follow-up: the cover dialog's checkmark on the first thumb, after the last thumb
MENU_TIMEOUT_MS = 8_000          # a menu or dialog to open; a list to show the wanted option
SUGGEST_TIMEOUT_MS = 8_000       # brand suggestions after typing
TAG_TIMEOUT_MS = 3_000           # a curated style tag to be offered
LEAVE_TIMEOUT_MS = 5_000          # the link that leaves the form; then the leave dialog to show
AFTER_LIST_MS = 45_000           # after List This Item: the page to leave the form
LEFT_FORM_MS = 3_000             # ... and, once it has, this long to settle before it is recorded
CLOSET_POLL_MS = 90_000          # then the closet is reloaded for this long until the new listing shows
CLOSET_EVERY_MS = 10_000         # ... once every this often
ID_SKEW_S = 600                  # a listing id created this long before the run started is still "new" (clock skew)
FIND_TRIES, FIND_WAIT_MS = 3, 10_000   # the closet check after a sleep: looks, and the wait between them (WO28)
POLL_MS = 250
PANEL_WAIT_MS = 8_000            # WO37: the Share Listing panel's Promote section, drawn a moment after the panel
SIZE_REPICKS = 4                 # WO37: a size menu that closed with no size is picked again — a plain click, the
#                                  keyboard, the tile's container, the button's own click (WO45 follow-up)
# WO45 follow-up (recorded live 2026-10-18, the Marc Jacobs bag): the form's size field abbreviates some sizes —
# Women › Bags shows the preselected "One Size" as "OS". The read-back takes either spelling.
SIZE_SHOWN = {"one size": ("OS",)}
# WO54 §1.1 (live 2026-11-09 8:01–8:04, the Moncler snowsuit, three times, then Poshmark paused for every item): the
# Baby tab's "12 Months" tile was picked, the menu closed and the field showed "12M" — Poshmark's own short form — and
# the read-back, comparing text, wanted "12 Months". Sizes are compared by MEANING (`size_meaning`): "12 Months" =
# "12M" = "12 mo", "0-3 Months" = "0-3M", "Newborn" = "NB", "One Size" = "OS", "2 T" = "2T"; a menu's own label words
# ("Waist 32", "Neck 15.5", "7.5 (Toddler Girl)") may be left out by the field. The number must be the same one:
# "12 Months" is never "9-12M" or "12-18M", "M" (medium) is never "12M", "7.5" never "17.5".
SIZE_LABEL_GROUPS = {"size": "label", "us": "label", "waist": "label", "neck": "label",
                     "toddler": "age", "little": "age", "big": "age", "baby": "age", "kid": "age", "kids": "age",
                     "boy": "boy", "boys": "boy", "girl": "girl", "girls": "girl"}
SIZE_LABEL_WORDS = frozenset(SIZE_LABEL_GROUPS)
_SIZE_GROUP_OF = {"boy": "gender", "girl": "gender"}


def size_meaning(text) -> list[str]:
    """A size as Poshmark writes it anywhere (a menu tile, the size field, the public listing), reduced to tokens of
    meaning: "12 Months" / "12M" / "12 mo" → ["12mo"]; "0 - 3 Months" → ["0-3mo"]; "Newborn" / "NB" → ["nb"];
    "One Size" / "OS" → ["os"]; "4 years" → ["4y"]; "7.5 (Toddler Girl)" → ["7.5", "toddler", "girl"]."""
    s = _key(str(text or ""))
    s = re.sub(r"\s*[-–—]\s*", "-", s)
    s = re.sub(r"\bnew\s*born\b|\bnb\b", " nb ", s)
    s = re.sub(r"\bone\s*size\b|\bo/s\b|\bos\b", " os ", s)
    s = re.sub(r"(\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?)\s*(?:months?|mos?|m)\b", r" \1mo ", s)
    s = re.sub(r"(\d+(?:\.\d+)?(?:-\d+(?:\.\d+)?)?)\s*(?:years?|yrs?|y)\b", r" \1y ", s)
    s = re.sub(r"\b(\d+)\s+t\b", r" \1t ", s)
    return [t for t in re.split(r"[\s,;/()|:]+", s) if t]


def size_same(want, seen) -> bool:
    """WO54 §1.1: does the field / page showing `seen` hold the size `want`, by meaning? Every token of `want` that
    isn't one of a menu's label words must be one of `seen`'s tokens (the label words count only when the field shows
    them too); blank never matches."""
    have = set(size_meaning(seen))
    words = size_meaning(want)
    shown_groups = {}
    for t in have:                                   # the label words the field does show, by group
        if t in SIZE_LABEL_GROUPS:
            g = SIZE_LABEL_GROUPS[t]
            shown_groups.setdefault(_SIZE_GROUP_OF.get(g, g), set()).add(g)
    core = []
    for t in words:
        if t not in SIZE_LABEL_GROUPS:
            core.append(t)
            continue
        g = SIZE_LABEL_GROUPS[t]
        shown = shown_groups.get(_SIZE_GROUP_OF.get(g, g))
        if shown and g not in shown:
            return False                             # "(Toddler Girl)" is never "(Toddler Boy)"
    return bool(have) and bool(core) and all(t in have for t in core)


class SizeShown(Contains):
    """The size as the form may show it: the size itself, the form's own abbreviation of it (SIZE_SHOWN), or the
    same size by meaning ("12 Months" = "12M": `size_same`, WO54 §1.1)."""

    def __init__(self, want: str):
        super().__init__(want)
        self.want = want
        self.aliases = tuple(SIZE_SHOWN.get(_key(want), ()))

    def matches(self, seen) -> bool:
        return (super().matches(seen) or any(Contains(a).matches(seen) for a in self.aliases)
                or size_same(self.want, seen))

    # equality and hash are Contains': SizeShown("7.5") == Contains("7.5") (the evidence and the older tests)

    def __repr__(self) -> str:                      # the evidence JSON: Contains' words, the abbreviation named
        return f"contains {self.want!r}" + (f" (or {', '.join(map(repr, self.aliases))})" if self.aliases else "")
UPDATE_TIMEOUT_MS = 15_000       # WO33: Update on the edit page, then the page leaving it
PUBLIC_CHECK_S, PUBLIC_EVERY_S = 20.0, 4.0   # ... then the public listing read until it agrees, every this often
ROOT_TEXT_MAX = 300              # a dropdown "root" showing more text than this holds more than one field

def _poshmark_live(url: str) -> bool | None:
    """The public listing for sale? The WO30 backfill checker (crosslist.poshmark_live), behind a name tests replace."""
    from thrift_agent.crosslist import poshmark_live
    return poshmark_live(url)


PUBLIC_STATE = _poshmark_live


def _poshmark_page(url: str) -> tuple[bool | None, int | None]:
    """WO41: (for sale, its price today) from the public listing (crosslist.poshmark_page), behind a name tests replace."""
    from thrift_agent.crosslist import poshmark_page
    return poshmark_page(url)


PUBLIC_PAGE = _poshmark_page


def _poshmark_text(url: str) -> dict | None:
    """WO50: the public listing's title and description (crosslist.poshmark_listing), behind a name tests replace."""
    from thrift_agent.crosslist import poshmark_listing
    return poshmark_listing(url)


PUBLIC_TEXT = _poshmark_text


def _money(text: str | None) -> float | None:
    """WO41: a price field's text as a number ("$25", "25.00" → 25.0); None when it holds none."""
    m = re.search(r"\d+(?:\.\d+)?", (text or "").replace(",", ""))
    return float(m[0]) if m else None


def _poshmark_cover(url: str) -> str | None:
    from thrift_agent.crosslist import poshmark_cover
    return poshmark_cover(url)


PUBLIC_COVER = _poshmark_cover                   # WO37: the public listing's cover, behind a name tests replace

# [id, visible text, "title|aria-label|data-et-name"] of each element in a list.
_ITEM_JS = """e => [e.id || '', (e.innerText || e.textContent || '').trim(),
    ['title', 'aria-label', 'data-et-name'].map(a => e.getAttribute(a) || '').join('|')]"""
_ITEMS_JS = f"els => els.map({_ITEM_JS})"
# The closet's listing links: [href, data-et-prop-listing_id, [its images' alt], the first line of its text] — a tile's
# title is the cover image's alt and the title link's first line ("<title>\n$90\nOS").
_LINKS_JS = """els => els.map(e => [e.getAttribute('href') || '', e.getAttribute('data-et-prop-listing_id') || '',
    [...e.querySelectorAll('img')].map(i => i.alt || '').filter(Boolean),
    ((e.innerText || '').trim().split('\\n')[0] || '').trim()])"""
# The page after Next, for the review stage: what is on it, not what to click.
_RECORD_JS = """() => {
  const shown = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const text = e => (e.innerText || e.value || '').trim().replace(/\\s+/g, ' ').slice(0, 160);
  const info = e => ({tag: e.tagName.toLowerCase(), text: text(e), id: e.id || null,
    et: e.getAttribute('data-et-name'), test: e.getAttribute('data-test'), type: e.getAttribute('type'),
    href: e.getAttribute('href'), disabled: !!e.disabled,
    cls: typeof e.className === 'string' ? e.className.slice(0, 160) : null});
  const all = sel => [...document.querySelectorAll(sel)].filter(shown);
  return {url: location.href, title: document.title,
    buttons: all('button, [role=button], input[type=submit], input[type=button]').map(info),
    tracked: all('[data-et-name]').map(info),
    headings: all('h1, h2, h3, h4').map(text).filter(Boolean),
    labels: all('label, legend').map(text).filter(Boolean),
    dialogs: all('[role=dialog], .modal').map(text)};
}"""


def _straight(s: str) -> str:
    """Curly apostrophes as typed on a phone ("Levi’s") -> the straight ones Poshmark's lists use."""
    return str(s or "").replace("’", "'").replace("‘", "'")


def _key(s: str) -> str:
    return re.sub(r"\s+", " ", _straight(s)).strip().casefold()


def listing_address(url: str, base_url: str = "https://poshmark.com") -> str | None:
    """The canonical address of a Poshmark listing — https://poshmark.com/listing/<slug>-<24 hex id>, as the first live
    listing's (2026-10-03) — or None for anything else. A query, a fragment or a final "/" is dropped."""
    u, base = urlparse((url or "").strip()), urlparse(base_url)
    path = u.path.rstrip("/")
    if (u.scheme, u.netloc) != (base.scheme, base.netloc) or not SEL["listing_url"].fullmatch(path):
        return None
    return f"{base_url}{path}"


def _letters(s: str) -> str:
    """ASCII letters and digits only, lowercased: how a title and its listing slug compare. Poshmark's slug drops
    everything but letters, digits and spaces and joins the words with "-", so "Toddler size 7.5" and
    "Toddler-size-75" are the same here (48 of 48 closet listings, 2026-10-03)."""
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]", "", s.lower())


def bundles_of(raw: list[tuple]) -> list[tuple[set, int]]:
    """WO71: the buyers' bundles as (their listing ids, their own count of items) from every story the page drew of
    them (pure). Live 2026-11-27 the page's state and the JSON it fetched while scrolled drew 40 bundles as 60
    stories — one bundle is every story with its id, or sharing a listing with one of them (two buyers' bundles of
    one listing then count as one: fewer bundles than Poshmark counts — never read in full, never a wrong "no")."""
    parent = list(range(len(raw)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    seen: dict = {}
    for i, (key, ids_, _n) in enumerate(raw):
        for mark in ([("bundle", key)] if key is not None else []) + [("listing", x) for x in ids_]:
            if mark in seen:
                parent[root(i)] = root(seen[mark])
            else:
                seen[mark] = i
    groups: dict[int, list] = {}
    for i, (key, ids_, n) in enumerate(raw):
        g = groups.setdefault(root(i), [set(), 0, []])
        g[0] |= ids_
        g[1] = max(g[1], n or 0)
        if key is not None and key not in g[2]:
            g[2].append(key)                     # its own id(s): the address of its own page, /bundles/<id>
    return [(ids_, n, keys) for ids_, n, keys in groups.values()]


def bundle_items(page: dict, drawn: set, count: int) -> set | None:
    """WO71: a bundle's items from its own page (pure): her listings found under the part named for the bundle,
    else every listing of hers on the page — taken only when they are exactly as many as the bundle counts and
    include every one already drawn on the list; anything else (fewer, more — the page also suggesting her other
    listings —, the page unread) is None: that bundle can't be told."""
    if page.get("error"):
        return None
    for ids_ in (page.get("in_bundle") or set(), page.get("ids") or set()):
        if len(ids_) == count and drawn <= ids_:
            return set(ids_)
    # live 2026-11-27: 15 bundles drawn with no listing whose own page lists none either — its item sold or taken
    # away: no listing of hers left in it. Only when the bundle's part is on the page and holds no listing of anyone
    if not drawn and not page.get("ids") and page.get("part") and page.get("part_listings") == 0:
        return set()
    return None


def _is_listing(obj) -> bool:
    """A listing object: a 24-hex "id" and a listing's own inventory (live 2026-11-27 a bundle's page also holds
    the bundle itself, its buyer and seller, and objects with a price — ids of the same kind: none of them has an
    inventory)."""
    lid = obj.get("id") if isinstance(obj, dict) else None
    return isinstance(lid, str) and bool(re.fullmatch(r"[0-9a-f]{24}", lid)) and isinstance(obj.get("inventory"), dict)


def _listing_objects(obj, depth: int = 0) -> int:
    """How many listing objects (`_is_listing`) are anywhere inside `obj`."""
    if depth > 12:
        return 0
    if isinstance(obj, dict):
        own = 1 if _is_listing(obj) else 0
        return own + sum(_listing_objects(v, depth + 1) for v in obj.values())
    if isinstance(obj, list):
        return sum(_listing_objects(v, depth + 1) for v in obj)
    return 0


def _others(part, seller, path: str = "", depth: int = 0, out: list | None = None) -> list:
    """For the reader check's record: the objects in a bundle's part that carry a 24-hex id, a price, inventory or
    cover photo and aren't her listing — their path and keys only (never a value), at most 6."""
    out = [] if out is None else out
    if depth > 12 or len(out) >= 6:
        return out
    if isinstance(part, dict):
        lid = part.get("id")
        if isinstance(lid, str) and re.fullmatch(r"[0-9a-f]{24}", lid) and \
                any(k in part for k in ("inventory", "price_amount", "cover_shot")) and \
                str(part.get("creator_id") or "") != str(seller or ""):
            out.append({"path": re.sub(r"\[\]", "", path)[:80], "keys": sorted(part)[:40],
                        "listing": _is_listing(part)})
        for k, v in part.items():
            _others(v, seller, f"{path}.{k}", depth + 1, out)
    elif isinstance(part, list):
        for v in part:
            _others(v, seller, f"{path}[]", depth + 1, out)
    return out


def _found(obj, key: str, depth: int = 0):
    """The first value of `key` anywhere inside `obj` (dicts and lists, 8 levels) — None when there is none."""
    if depth > 8:
        return None
    if isinstance(obj, dict):
        if obj.get(key) not in (None, ""):
            return obj[key]
        values = obj.values()
    elif isinstance(obj, list):
        values = obj
    else:
        return None
    for v in values:
        if (got := _found(v, key, depth + 1)) is not None:
            return got
    return None


def posh_slug(title: str) -> str:
    """The slug Poshmark gives a listing with this title: "Top - Black" -> "Top-Black", "7.5" -> "75"."""
    return "-".join(re.sub(r"[^A-Za-z0-9\s]", "", title).split())


def _created_id(urls: list[str]) -> str | None:
    """The listing id Poshmark names in its redirect after List This Item (?created_listing_id=<id>), if any."""
    for url in urls:
        if m := SEL["created_id"].search(url):
            return m["id"]
    return None


def _id_time(listing_id: str) -> int:
    """The creation time (epoch seconds) in a listing id: its first 8 hex digits, as in any MongoDB ObjectId."""
    return int(listing_id[:8], 16)


def _is(want: str, el_id: str, text: str, attrs: str, loose: bool = False) -> bool:
    """Is this list element the option `want`? Its visible text or that text's first line (an item may show a
    description under its label), case, spacing and curly quotes ignored; its id "size-<want>"; or its title /
    aria-label / data-et-name. `loose` also takes "<want> (...)"."""
    w = _key(want)
    first = text.strip().splitlines()[0] if text.strip() else ""
    if w in (_key(text), _key(first)) or el_id == f"size-{want}" or any(_key(a) == w for a in attrs.split("|") if a):
        return True
    return loose and re.fullmatch(rf"{re.escape(w)}(?:\s*\(.*\))?", _key(text)) is not None


ALLOW_STYLE_TAGS = False     # the owner, 2026-10-12: no style tags on Poshmark


def _brand_queries(name: str) -> list[str]:
    """What to type for a brand: the name, then other spellings of the SAME name ("J.Crew" -> "J. Crew": Poshmark's
    search takes the text as written) — never a word of it (the owner, 2026-10-11: "Solid & Striped" must never find
    a brand called "Solid"; WO27 typed the longest word)."""
    return brands.spellings(name)


def _offer(options: list[str], limit: int = 12) -> str:
    if not options:
        return ""
    more = "..." if len(options) > limit else ""
    return f" (it offers: {', '.join(options[:limit])}{more})"


async def _click(el: ElementHandle) -> None:
    """A real click on the element Poshmark listens on: a menu item's inner <a> when it has one."""
    inner = await el.query_selector("a")
    await (inner or el).click()


def _squash(text: str | None) -> str:
    """Text compared as text: line breaks and runs of spaces as one space (WO50: a description read back)."""
    return " ".join(str(text or "").split())


# WO52 §2: the text fields found again when Poshmark changes its form — by their label / placeholder words, else by the
# model (heal.pick over the page's snapshot; never one of NEVER — the controls that list, save, discard, delete or
# update, pressed by code alone) — and the selector that worked learned for next time.
HEAL_LABELS = {"title": r"\btitle\b|what are you selling", "description": r"descri", "brand": r"\bbrand|designer",
               "sku": r"\bsku\b"}
NEVER = ['button[data-et-name="list"]', '[data-et-name="save_draft"]', '[data-et-name="discard"]',
         '[data-et-name="delete"]', 'button[data-et-name="update"]', 'button[data-et-name="next"]',
         'button[type="submit"]', '[data-et-name="share"]']
FIND_MS = 10_000


async def _type(loc: Locator, text: str) -> None:
    await loc.fill("")
    await human_type(loc, text)


class PoshmarkPoster(Poster):
    name = "poshmark"
    base_url = "https://poshmark.com"
    counts_drafts = True                 # the create page shows "Drafts N": Poster.post checks each dry-run left none

    def __init__(self, username: str, aliases: brands.Aliases | None = None):
        self.username = username
        self.aliases = aliases or brands.Aliases(None)       # Poshmark's spelling of a brand, learned (WO27)
        self.notes: list[str] = []
        self.guesses: list[str] = []
        self.chosen: dict = {}                             # what the form got where it differs from the Render
        self._roots: dict[str, ElementHandle | None] = {}   # dropdown -> the element that shows its choice
        self._state: dict = {}                             # what fill() saw for read_back: thumbnails, Smart Sell
        self._render: Render | None = None
        self._trace_dir: Path | None = None                # WO45 follow-up: a dry run's size-menu trace (Poster.post)
        self._closet_before: set[str] = set()              # the closet's listing ids before this post
        self._started = 0.0                                # when this post started (epoch s): new ids are younger
        self._clicked_at = 0.0                             # WO53: when List This Item was pressed (epoch s, UTC)
        self.landing: str | None = None                    # WO53 §1/§7: where Poshmark landed after the click
        self.public_get = None                             # WO53: Poshmark's public pages (postcheck._get; tests' stand-in)
        self.held: set[str] = set()                        # addresses other items hold: never taken for this one
        # The supervised first publish: an async (render, panel text) -> bool, True only when the owner typed LIST.
        self.confirm = None
        self.learned: heal.Learned | None = None            # WO52 §2: the selectors learned, kept beside the database
        self.ask = None                                    # brain.llm.ask (a fake in the tests)
        self.heal_model: str | None = None
        self._found: dict[str, Locator] = {}               # a field a fallback found: its read-back reads it too

    @property
    def create_url(self) -> str:
        return f"{self.base_url}/create-listing"

    async def check_account(self, page: Page) -> None:
        await page.goto(f"{self.base_url}/closet/{self.username}")
        await page.wait_for_load_state("domcontentloaded")
        if "/login" in page.url:
            raise AccountBlocked("not logged in to Poshmark in the poster profile")
        if await SEL["captcha"](page).count():
            raise AccountBlocked("CAPTCHA shown — solve it by hand in the poster window")
        if await SEL["restricted_banner"](page).count():
            raise AccountBlocked("Poshmark account is restricted", page="restricted")   # WO74 §8 6: its reason is hers
        # What the closet lists now, so a new listing can be told from an older one with the same title.
        self._started = time.time()
        rows = await SEL["closet_links"](page).evaluate_all(_LINKS_JS)
        self._closet_before = set(self._listings(rows))

    async def drafts(self, page: Page) -> int | None:
        """The count in the create page's Drafts panel ("Drafts 0"), or None when it can't be read."""
        count = SEL["drafts_count"](page).first
        try:
            await count.wait_for(state="attached", timeout=MENU_TIMEOUT_MS)
            text = (await count.text_content() or "").strip()
        except PlaywrightTimeout:
            return None
        return int(text) if text.isdigit() else None

    # ---------------------------------------------------------------- WO52 §2: a field found again

    def _store(self) -> heal.Learned:
        if self.learned is None:
            self.learned = heal.store()
        return self.learned

    def _loc(self, page: Page, key: str) -> Locator:
        """The field as found this run (a fallback's), else its recorded selector."""
        return self._found.get(key) or SEL[key](page)

    async def _find(self, page: Page, key: str) -> Locator:
        """The field `key`: a learned selector, the recorded one (waited for), its label / placeholder, then the model.
        PosterError when none of them finds it (the step fails as before)."""
        for sel in self._store().for_site("poshmark").get(key) or []:
            loc = page.locator(sel)
            try:
                if await loc.count() == 1 and await loc.first.is_visible():
                    self._found[key] = loc
                    return loc
            except PlaywrightError:
                continue
        loc = SEL[key](page)
        try:
            await loc.first.wait_for(state="visible", timeout=FIND_MS)
            return loc
        except PlaywrightTimeout:
            pass
        rx = re.compile(HEAL_LABELS.get(key, re.escape(key)), re.I)
        for cand in (page.get_by_label(rx), page.get_by_placeholder(rx)):
            shown = [cand.nth(i) for i in range(await cand.count())]
            shown = [c for c in shown if await c.is_visible() and await c.evaluate("e => e.tagName") in
                     ("INPUT", "TEXTAREA")]
            if len(shown) == 1:
                return await self._learned_loc(page, key, shown[0], "label")
        cands = await page.evaluate(heal.SNAPSHOT_JS, [NEVER, heal.MAX_CANDIDATES, heal.NEVER_HREF])   # WO54: + links
        try:
            image = await page.screenshot()
        except PlaywrightError:
            image = None
        from thrift_agent.brain import llm
        chosen = await asyncio.to_thread(heal.pick, self.ask or llm.ask, "element", "poshmark", key, "", cands,
                                         self.heal_model or heal.model_for(), image)
        if chosen:
            return await self._learned_loc(page, key, page.locator(f'[data-thrift-ai="{chosen}"]').first, "ai")
        raise PosterError(f"{key}: not on the page — the form changed (its recorded field, label and the model all "
                          f"missed)")

    async def _learned_loc(self, page: Page, key: str, loc: Locator, how: str) -> Locator:
        """A fallback's find: used for the rest of this run, its stable selector kept (said ONCE in the private chat)."""
        self._found[key] = loc
        try:
            sel = await loc.evaluate(heal.STABLE_JS)
        except PlaywrightError:
            sel = None
        self.notes.append(f"{key}: found by {'the model' if how == 'ai' else 'its label'}")
        if self._store().learn("poshmark", key, sel, how):
            from thrift_agent import notify
            notify.say(heal.moved_line("poshmark", key))
        return loc

    # ---------------------------------------------------------------- fill

    async def fill(self, page: Page, r: Render) -> None:
        """WO27: never stops to ask. A brand, subcategory, size or colour the form doesn't offer exactly is its best
        guess (self.guesses, reported in "Posted ✓"); a REQUIRED field it can't fill at all skips the item (Skipped)."""
        self._roots, self._state, self._render, self.chosen, self._found = {}, {}, r, {}, {}
        await self._photos(page, r)
        await _type(await self._find(page, "title"), r.title)
        await settle(page)
        await (await self._find(page, "description")).fill(r.description)
        await settle(page)
        await self._category(page, r)
        await self._size(page, r)
        await self._condition(page, r)
        await self._brand(page, r)
        await self._colors(page, r)
        await self._tags(page, r)
        await self._price(page, r)
        await self._sku(page, r)
        await settle(page)

    async def _photos(self, page: Page, r: Render) -> None:
        """Upload, apply Poshmark's cover dialog, then wait until every thumbnail shows. A thumbnail shortfall is
        noted and left to the diff (read_back counts them), so a dry-run still fills and records the rest of the
        form; a dialog that isn't the recorded cover dialog fails the item."""
        thumbs = SEL["photo_thumbs"](page)
        baseline = await thumbs.count()
        self._state["thumb_baseline"] = baseline
        await SEL["photo_input"](page).set_input_files(r.photos)
        want, waited = baseline + len(r.photos), 0
        while True:
            if await self._dialog_after_upload(page, len(r.photos)):
                continue                               # the cover dialog was applied: now the tiles
            if (have := await thumbs.count()) >= want:
                break
            if waited >= THUMB_TIMEOUT_MS:
                self.notes.append(f"only {have - baseline}/{len(r.photos)} photo thumbnails after "
                                  f"{THUMB_TIMEOUT_MS // 1000}s")
                break
            await page.wait_for_timeout(THUMB_POLL_MS)
            waited += THUMB_POLL_MS
        await settle(page, 1, 2)
        await self._dialog_after_upload(page, len(r.photos))    # one that came late

    async def _dialog_after_upload(self, page: Page, n_photos: int) -> bool:
        """True when Poshmark's cover dialog was open and has been applied. Any other dialog fails the item
        (Poster.post keeps the screenshot and the page): stop, don't guess which of its buttons keeps the photos."""
        dialog = SEL["cover_dialog"](page)
        if await dialog.count():
            if "cover_dialog" in self._state:
                raise PosterError("Poshmark's cover dialog opened again after Apply")
            await self._apply_cover(page, dialog, n_photos)
            return True
        other = SEL["any_dialog"](page)
        if await other.count():
            text = re.sub(r"\s+", " ", await other.first.inner_text()).strip()
            raise PosterError(f"a dialog that isn't recorded opened after the photo upload: '{text[:120]}'")
        return False

    async def _apply_cover(self, page: Page, dialog: Locator, n_photos: int) -> None:
        """The recorded "Select a Covershot." dialog: every uploaded photo listed, the first (our cover) preselected,
        a crop frame with a zoom slider and rotate buttons, Cancel / Apply. Poshmark's default crop is kept: the frame,
        the slider and the rotate buttons are never touched; Apply, then the dialog must close. A dialog that differs
        from the recording fails the item."""
        differs = []
        # WO45 (live 2026-10-18, the Ralph Lauren shirt's one photo): for ONE photo Poshmark's dialog has no "Select a
        # Covershot." title and no thumbnail strip — the crop frame, the zoom slider, "Replace Photo", Cancel and Apply
        # only. The same dialog, the same Apply; nothing to select.
        single = n_photos == 1 and not await SEL["cover_thumbs"](dialog).count()
        if not await SEL["cover_title"](dialog).count() and not single:
            differs.append("no 'Select a Covershot.' title")
        if await SEL["cover_crop"](dialog).count() != 1:
            differs.append("no crop frame")
        apply = SEL["cover_apply"](dialog)
        if await apply.count() != 1:
            differs.append("no Apply button")
        elif _key(await apply.inner_text()) != "apply":
            differs.append(f"the confirm button reads '{(await apply.inner_text()).strip()}'")
        if differs:
            raise PosterError("Poshmark's cover dialog differs from the recorded one: " + "; ".join(differs))
        thumbs, waited, have = SEL["cover_thumbs"](dialog), 0, n_photos
        if not single:
            while (have := await thumbs.count()) < n_photos:      # it may list the photos as they are read
                if waited >= THUMB_TIMEOUT_MS:
                    raise PosterError(f"Poshmark's cover dialog lists {have} of {n_photos} photos")
                await page.wait_for_timeout(THUMB_POLL_MS)
                waited += THUMB_POLL_MS
            # WO45 follow-up (live 2026-10-18, the Marc Jacobs bag's 11 photos): the green checkmark on the first thumb
            # comes a moment after the last thumbnail is listed — it is waited for, never read once
            waited = 0
            while not await SEL["cover_selected"](thumbs.first).count():
                if waited >= CHECKMARK_TIMEOUT_MS:
                    raise PosterError("Poshmark's cover dialog did not preselect the first photo (the cover)")
                await page.wait_for_timeout(THUMB_POLL_MS)
                waited += THUMB_POLL_MS
        self._state["cover_dialog"] = {"photos": have, "crop": "Poshmark's default",
                                       **({"variant": "one photo: no title, no thumbnails"} if single else {})}
        await settle(page, 0.5, 1.2)
        await apply.click()
        try:
            await dialog.wait_for(state="hidden", timeout=MENU_TIMEOUT_MS)
        except PlaywrightTimeout:
            raise PosterError("Poshmark's cover dialog did not close after Apply") from None
        await settle(page, 0.5, 1.2)

    async def _category(self, page: Page, r: Render, trigger: Locator | None = None) -> None:
        et = r.department.strip().lower()
        if et not in DEPARTMENTS:                      # WO58: never skipped — the closest department Poshmark has
            et = department_for(r)
            self.guesses.append(f"department set to '{et.title()}' (Poshmark has no '{r.department}')")
        trigger = SEL["category_open"](page) if trigger is None else trigger   # WO43: the edit page's own field
        await self._remember("category", trigger)
        await trigger.click()
        dept, back = SEL["department"](page, et), SEL["department_all"](page)
        await self._wait(dept.or_(back), "the category menu")
        if not await dept.count():                     # it reopened inside a department: back to the list
            await back.first.click()
            await self._wait(dept, "the department list")
        await dept.first.click()
        await settle(page, 0.3, 0.8)
        picked, options = await self._choose(page, SEL["category_items"](page), r.category)
        if not picked:
            if not options:
                raise PosterError(f"the {r.department} category list did not show")
            guess = matching(r.category, options)          # WO36: exact, else the one longer name — never similar
            how = None
            if guess is None:                              # WO58: never skipped — the closest the form has
                guess, how = closest_option(r.category, options, f"{r.subcategory or ''} {r.title or ''}") \
                    or (None, None)
            if guess is None or not (await self._choose(page, SEL["category_items"](page), guess))[0]:
                raise PosterError(f"Poshmark's {r.department} category '{guess or r.category}' couldn't be picked"
                                  f"{_offer(options)}")
            self.chosen["category"] = guess
            self.guesses.append(f"category set to '{guess}' (from '{r.category}'" + (f": {how})" if how else ")"))
        await settle(page, 0.3, 0.8)
        await self._subcategory(page, r)

    async def _subcategory(self, page: Page, r: Render) -> None:
        """The subcategory menu opens by itself once a category is picked; "None" is one of its options. Its options
        are the <a> elements: a click on their <li> does not register."""
        items = SEL["subcategory_items"](page)
        try:
            await items.first.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
        except PlaywrightTimeout:
            if r.subcategory:
                raise PosterError(f"no subcategory menu opened after {r.department}/{r.category}") from None
            return
        await self._remember("subcategory", items.first)
        picked, options = await self._choose(page, items, r.subcategory or "None")
        if not picked and r.subcategory:                 # the closest one, else none (a subcategory is optional)
            guess = matching(r.subcategory, [o for o in options if _key(o) != "none"])
            picked = guess is not None and (await self._choose(page, items, guess))[0]
            self.chosen["subcategory"] = guess if picked else None
            if not picked:
                picked = (await self._choose(page, items, "None"))[0]
            self.guesses.append(f"subcategory set to '{guess}' (from '{r.subcategory}')" if self.chosen["subcategory"]
                                else f"subcategory left out (Poshmark has no '{r.subcategory}' under {r.category})")
        if not picked:
            raise PosterError(f"the subcategory menu has no 'None'{_offer(options)}")
        await settle(page, 0.3, 0.8)

    async def _trace(self, page: Page, label: str) -> None:
        """WO45 follow-up (the Bags menu's "One Size", live: three failures and nothing to read but the end): a DRY
        RUN records the size menu after each step — the page (png) and what the size field, the tiles, the Done
        buttons and the focus show (json) — as `<sku>-poshmark-trace-<nn>-<label>.*` in failed/shots. Never in a
        publish; best effort."""
        if not self._trace_dir:
            return
        self._trace_n = getattr(self, "_trace_n", 0) + 1
        base = self._trace_dir / f"{self._render.sku}-poshmark-trace-{self._trace_n:02d}-{label}"
        try:
            await page.screenshot(path=str(base.with_suffix(".png")), full_page=True, timeout=10_000)
            state = await page.evaluate("""() => {
                const f = document.querySelector('[data-test="size"]');
                const root = f && f.closest('[data-test="dropdown"]');
                const menu = root && root.querySelector('.dropdown__menu');
                const vis = (e) => !!(e && (e.offsetWidth || e.offsetHeight));
                const tiles = [...document.querySelectorAll('button.multi-size-selector__button')]
                    .map(b => ({text: b.textContent.trim(), cls: b.className, li: b.closest('li')?.className,
                                visible: vis(b)}));
                const done = [...document.querySelectorAll('button[data-et-name="apply"]')]
                    .map(b => ({on: b.getAttribute('data-et-on-name'), cls: b.className, visible: vis(b)}));
                const a = document.activeElement;
                return {field: f ? f.textContent.trim() : null, field_cls: f ? f.className : null,
                        root_cls: root ? root.className : null, menu_cls: menu ? menu.className : null,
                        menu_visible: vis(menu), tiles, done,
                        active: a ? `${a.tagName}#${a.id}.${a.className}` : null};
            }""")
            base.with_suffix(".json").write_text(json.dumps(state, indent=1), encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass

    async def _size(self, page: Page, r: Render) -> None:
        choice = size_choice(r)
        if choice is None:                             # WO58: no size at all reached the form (the agent's own size
            choice = SizeChoice(None, "", False)       # is set at the price — pipeline.settle_size): the menu decides
        where = f"{r.department}/{r.category}" + (f" ({choice.tab})" if choice.tab else "")
        await SEL["size_open"](page).click()
        await self._trace(page, "menu-opened")
        if choice.tab:
            picked, tabs = await self._choose(page, SEL["size_tabs"](page), choice.tab)
            if picked:
                await settle(page, 0.3, 0.8)
            elif choice.verified and tabs:             # no tabs at all: a category with one menu (Women's shoes)
                self.guesses.append(f"size tab '{choice.tab}' not offered{_offer(tabs)}: picked from the menu shown")
            await self._trace(page, "tab")
        # WO45 follow-up (recorded live 2026-10-18, the Marc Jacobs bag, traced): Women › Bags PRESELECTS its one
        # tile — the menu opens with "One Size" selected and the field reading "OS" — and a click on a selected tile
        # toggles it OFF (the menu closes, the field says "Select Size"): three live failures. A size the form shows
        # already is kept: Done pressed when it is there, the tile never touched.
        shown = re.sub(r"\s+", " ", await SEL["size_open"](page).inner_text()).strip()
        if not choice.button and shown and not re.search(r"select|size\s*$|required", shown, re.I):
            choice = SizeChoice(choice.tab, shown, choice.verified)      # WO58: the form's own preselected size kept
        if choice.button and SizeShown(choice.button).matches(shown):
            self.notes.append(f"size '{choice.button}' was preselected by Poshmark (the field shows '{shown}')")
            await self._trace(page, "preselected")
            done = SEL["size_done"](page)
            if await done.count():
                try:
                    await done.first.click(timeout=2_000)
                except PlaywrightTimeout:              # the menu closed under it: the size stays on the form
                    pass
            self._state["size_menu"] = "preselected"
            await settle(page, 0.3, 0.8)
            return
        if choice.button:
            picked, sizes = await self._choose(page, SEL["size_buttons"](page), choice.button, loose=choice.loose)
        else:                                          # WO58: no size to look for — the menu's own values, read
            picked, sizes = False, (await self._pick(page, SEL["size_buttons"](page), NO_SUCH_SIZE,
                                                     timeout_ms=3_000))[1]
        await self._trace(page, "picked")
        if not picked:
            if not sizes:
                raise PosterError(f"the size menu for {where} shows no sizes")
            found = menu_size(choice.button, sizes, f"{r.subcategory or ''} {r.category or ''} {r.title or ''}")   # WO50
            guess, how = found if found else (last_choice(sizes), "nothing on the menu is near it")   # WO58
            if guess is None or not (await self._choose(page, SEL["size_buttons"](page), guess))[0]:
                raise PosterError(f"Poshmark's size '{guess or choice.button}' on the {where} menu couldn't be picked"
                                  f"{_offer(sizes, 30)}")
            self.chosen["size"] = guess
            self.guesses.append(f"size set to '{guess}' (from '{choice.button or 'no size'}': {how})")
            choice = SizeChoice(choice.tab, guess, choice.verified)
        await self._confirm_size(page, choice)
        await settle(page, 0.3, 0.8)

    async def _confirm_size(self, page: Page, choice: SizeChoice) -> None:
        """After the pick, Poshmark's size menu either waits for Done (the inspection, 2026-09-29) or closes by itself
        with the size on the form's size field (Kids shoes, Mac dry-run #2, 2026-10-01). Either is fine, for any size.
        WO37 (live: the Marc Jacobs bag's "One Size"): a pick that didn't register — the menu closed, or Done was
        pressed, and the form still shows no size — is picked again, twice at most. Anything else fails the item
        (Poster.post keeps the screenshot and the page)."""
        done, field, sizes = SEL["size_done"](page), SEL["size_open"](page), SEL["size_buttons"](page)
        waited, repicked, closed_since = 0, 0, None

        async def shown_now() -> str:
            return re.sub(r"\s+", " ", await field.inner_text()).strip() if await field.count() else ""

        async def pick_again() -> None:
            nonlocal repicked, closed_since
            repicked += 1
            if not await sizes.count():
                await field.click()                    # the menu opened again
            if choice.tab:
                await self._choose(page, SEL["size_tabs"](page), choice.tab)
            # WO45 follow-up (live: the Marc Jacobs bag, three times — a Bags menu with one "One Size" tile whose
            # click never registered): the second pick presses the tile with the keyboard (focus, Space), the third
            # clicks its own container (div.multi-size-selector__button__container, the live markup) — each a real
            # event; the read-back keeps the last word
            try:
                el, _ = await self._pick(page, sizes, choice.button, loose=choice.loose)
                container = None
                if el is not None and repicked >= 3:
                    parent = (await el.evaluate_handle("e => e.parentElement")).as_element()
                    if parent is not None and "button__container" in (await parent.get_attribute("class") or ""):
                        container = parent
                if el is None:
                    await self._choose(page, sizes, choice.button, loose=choice.loose)
                elif repicked == 1:                    # first a plain click again (CI's macOS: the keyboard press
                    await _click(el)                   # on a tile just redrawn doesn't always register)
                    self.notes.append(f"size '{choice.button}' picked again")
                elif repicked == 2:
                    await el.focus()
                    await page.keyboard.press("Space")
                    self.notes.append(f"size '{choice.button}' picked again with the keyboard")
                elif repicked == 3 and container is not None:
                    await _click(container)
                    self.notes.append(f"size '{choice.button}' picked again on its tile's container")
                else:                                  # the last word: the button's own click(), never a menu item's
                    await el.evaluate("e => e.click()")
                    self.notes.append(f"size '{choice.button}' picked again with the button's own click")
            except PlaywrightError as e:               # the tile was drawn again under us (CI, macOS): a plain pick
                if "not attached" not in str(e) and "detached" not in str(e):
                    raise
                await self._choose(page, sizes, choice.button, loose=choice.loose)
                self.notes.append(f"size '{choice.button}' picked again (the tile had been redrawn)")
            await self._trace(page, f"repick-{repicked}")
            closed_since = None

        def how(menu: str) -> str:
            return menu + (f" (picked {repicked + 1}×)" if repicked else "")

        while True:
            if await done.count():                     # (b) Done to press
                try:
                    await done.first.click(timeout=2_000)
                except PlaywrightTimeout:              # the menu closed under it: looked at again below
                    pass
                else:
                    await self._trace(page, "done-pressed")
                    for _ in range(4):                 # the size field follows the press
                        if SizeShown(choice.button).matches(await shown_now()):
                            break
                        await page.wait_for_timeout(POLL_MS)
                    if SizeShown(choice.button).matches(await shown_now()) or repicked >= SIZE_REPICKS:
                        self._state["size_menu"] = how("Done")      # (the read-back has the last word)
                        return
                    await pick_again()                 # Done, and still no size: the pick hadn't registered
                    continue
            shown = await shown_now()
            if not await sizes.count() and SizeShown(choice.button).matches(shown):
                self._state["size_menu"] = how("closed by itself")   # (a) the menu closed with the size on the form
                return
            if await sizes.count():
                closed_since = None
            elif closed_since is None:
                closed_since = waited
            elif waited - closed_since >= 1_000 and repicked < SIZE_REPICKS:
                await pick_again()                     # closed a second ago with no size on the form
            if waited >= MENU_TIMEOUT_MS * (1 + repicked):
                await self._trace(page, "given-up")
                raise PosterError(f"after picking '{choice.button}' the size menu neither showed Done nor closed with "
                                  f"that size on the form (the size field shows '{shown}')")
            await page.wait_for_timeout(POLL_MS)
            waited += POLL_MS

    async def fix(self, page: Page, r: Render, diff: dict) -> bool:
        """WO36 §4, once: the brand (optional) cleared when the form shows another one; the title, description,
        category (with its subcategory and the size after it), size, condition and price filled again. Colours and
        photos are left to the diff (a second pass over the colour tiles would turn them off)."""
        done: list[str] = []
        try:
            if "brand" in diff:
                await self._loc(page, "brand").fill("")
                self.chosen["brand"] = None
                self.guesses.append(f"brand left empty: the form read '{diff['brand'][1]}', not '{diff['brand'][0]}'")
                done.append("brand")
            if "title" in diff:
                await _type(self._loc(page, "title"), r.title)
                done.append("title")
            if "description" in diff:
                await self._loc(page, "description").fill(self.chosen.get("description", r.description))
                done.append("description")
            if "category" in diff or "subcategory" in diff:
                await self._category(page, r)
                done.append("category")
            if ("size" in diff or "category" in done) and size_choice(r) is not None:
                await self._size(page, r)
                done.append("size")
            if "condition" in diff:
                await self._condition(page, r)
                done.append("condition")
            if "price" in diff or "original_price" in diff:
                await self._price(page, r)
                done.append("price")
        except (AccountBlocked, Cancelled, Skipped):
            raise
        except Exception as e:  # noqa: BLE001 — the second read-back says what is still wrong
            self.notes.append(f"putting {', '.join(diff)} right stopped: {type(e).__name__}: {e}")
        if done:
            await settle(page)
        return bool(done)

    async def _condition(self, page: Page, r: Render) -> None:
        """Clicked by Poshmark's code, then checked by the label the item shows over its description."""
        label, code = CONDITION_TO_POSH[r.condition], CONDITION_CODES[r.condition]
        trigger = SEL["condition_open"](page)
        await self._remember("condition", trigger)
        await trigger.click()
        option = SEL["condition_option"](page, code).first
        try:
            await option.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
        except PlaywrightTimeout:                      # the codes are verified: a missing one means the form changed
            raise PosterError(f"the condition menu has no '{label}' ({code})") from None
        shown = (await option.inner_text()).strip().splitlines()
        if not shown or _key(shown[0]) != _key(label):
            raise PosterError(f"condition {code} reads '{shown[0] if shown else ''}', expected '{label}'")
        await option.click()
        await settle(page, 0.3, 0.8)

    async def _brand(self, page: Page, r: Render, in_text: bool = True) -> None:
        """WO36 (the owner, 2026-10-12): our names in order — the brand as shops list it, the label's text, the alias
        file's names, the two parts of a name like "MNG (Mango)" (brands.candidates) — each typed as written and in
        the other spellings of the same name, never a word of it; picked when Poshmark lists it exactly (case, spaces,
        punctuation aside), else the ONE suggestion that is a whole name of ours followed by more words ("Alo" →
        "ALO Yoga"); else Brand left empty (it is optional), the note listing what Poshmark offered so the alias can be
        added. Another spelling of the same name it had to resolve is learned ("J.Crew" → "J. Crew")."""
        if not r.brand:
            return
        names = brands.candidates(r.brand, r.brand_label, self.aliases)
        box, items = await self._find(page, "brand"), SEL["brand_options"](page)
        options: list[str] = []
        for name in names:
            known = self.aliases.alias(name)               # a spelling learned before ("J. Crew") is typed first
            first = [known] if known and brands.spelling_of(name, known) else []
            for query in dict.fromkeys([*first, *_brand_queries(name)]):
                await _type(box, _straight(query))
                picked, offered = await self._choose(page, items, name, timeout_ms=SUGGEST_TIMEOUT_MS)
                hit = name if picked else brands.exact(name, offered)       # "J. Crew" for "J.Crew"
                if not picked and hit is not None:
                    picked = (await self._choose(page, items, hit))[0]
                if picked:
                    shown = next((o for o in offered if _key(o) == _key(hit)), hit)
                    self._brand_chosen(r, name, shown)
                    await settle(page)
                    return
                options += [o for o in offered if o not in options]
        choice, note = brands.pick_any(names, options)     # no exact name: the ONE longer one ("Alo" → "ALO Yoga")
        shown = choice is not None and (await self._choose(page, items, choice))[0]
        if choice is not None and not shown:               # it came from an earlier query: asked for by its own name
            await _type(box, _straight(choice))
            shown = (await self._choose(page, items, choice, timeout_ms=SUGGEST_TIMEOUT_MS))[0]
        if shown:
            self.chosen["brand"] = choice
        else:
            await box.fill("")                             # optional: left empty rather than a wrong brand
            self.chosen["brand"] = None
            if choice is not None:
                note = f"brand left empty: '{choice}' didn't take{brands.offered(options)}"
            # WO59 (the owner, 2026-11-10: "Post on Poshmark anyway, with no brand. The brand still goes in the title
            # and description"): never a failure — the field stays empty, the brand is said in the text
            if in_text:
                await self._brand_in_text(page, r)
            note = (f"Poshmark: '{brand_shown(r.brand)}' isn't in Poshmark's brand list — posted with the brand in the "
                    f"title and description{brands.offered(options)}")
        if note:
            self.guesses.append(note)
        await settle(page)

    async def _brand_in_text(self, page: Page, r: Render) -> None:
        """WO59: the brand Poshmark's list lacks goes in the text — the title names it already (brand first: the copy's
        rule), the description gets ONE line "Brand: Mango" (the brand as a shop sign writes it) unless it says so
        already; the read-back then expects that description (self.chosen["description"])."""
        text = with_brand_line(r.description, r.brand)
        if text == r.description:
            return
        await (await self._find(page, "description")).fill(text)
        self.chosen["description"] = text

    def _brand_chosen(self, r: Render, name: str, shown: str) -> None:
        """Poshmark lists this name of ours: picked. Reported when it isn't our brand as written (case aside) nor the
        alias file's name for it (nothing new to say); another spelling of the same name — or one of its two parts —
        is learned ("J.Crew" → "J. Crew", "MNG (Mango)" → "Mango")."""
        self.chosen["brand"] = shown
        if shown.lower() == r.brand.lower():
            return
        if (self.aliases.alias(r.brand) or "").lower() != shown.lower():
            self.guesses.append(f"brand set to '{shown}' (from '{r.brand}')")
        self.aliases.learn(r.brand, shown)                 # learn() keeps spellings of the same name only

    async def _colors(self, page: Page, r: Render) -> None:
        colors = [c for c in r.colors if c][:2]
        if not colors:
            return
        trigger = SEL["color_open"](page)
        await self._remember("colors", trigger)
        await trigger.click()
        chosen = []
        for color in colors:
            picked, options = await self._choose(page, SEL["color_tiles"](page), color)
            if not picked:                             # optional: a colour the form doesn't offer is left out (WO27)
                self.guesses.append(f"colour '{color}' left out (not offered{_offer(options, 15)})")
                continue
            chosen.append(color)
            await settle(page, 0.2, 0.6)
        self.chosen["colors"] = chosen
        done = SEL["color_done"](page)
        await self._wait(done, "the colour menu's Done button")
        await done.first.click()
        await settle(page, 0.3, 0.8)

    async def _tags(self, page: Page, r: Render) -> None:
        """No style tags (the owner, 2026-10-12: the Alo set's "Coord Sets" and "Athleisure" were deleted by hand) — an
        item processed before keeps its tags in the render, never filled. (WO12's curated-tag step below stays for the
        record: each tag typed and picked from Poshmark's own suggestions, one it doesn't offer left out.)"""
        if not ALLOW_STYLE_TAGS:
            return
        box, skipped = SEL["style_tag"](page), []
        for tag in [t for t in r.tags if t][:3]:
            await _type(box, tag)
            picked, _ = await self._choose(page, SEL["tag_options"](page), tag, timeout_ms=TAG_TIMEOUT_MS)
            if not picked:
                await box.fill("")
                skipped.append(tag)
                continue
            await settle(page, 0.2, 0.6)
        if await SEL["tag_options"](page).count():     # a list left open (after a skipped tag) would cover the price
            await box.press("Escape")
        if skipped:
            self.notes.append(f"style tags Poshmark doesn't offer, left out: {', '.join(skipped)}")

    async def _price(self, page: Page, r: Render) -> None:
        """The Listing Price dialog: listing price, original price (the retail price, else empty), Smart Sell must
        be off (asserted, never toggled), Shipping Discount left at No Discount, then Done."""
        await SEL["listing_price"](page).click()
        dialog = SEL["price_dialog"](page)
        await self._wait(dialog, "the Listing Price dialog")
        await _type(SEL["dialog_listing_price"](page), str(r.price))
        original = SEL["dialog_original_price"](page)
        await original.fill("")
        if r.original_price:
            await _type(original, str(r.original_price))
        smart_sell = SEL["dialog_smart_sell"](dialog)
        if (n := await smart_sell.count()) != 1:
            raise PosterError(f"the Listing Price dialog has {n} checkboxes; expected one (Smart Sell)")
        if await smart_sell.is_checked():
            raise PosterError("Smart Sell is on in the Listing Price dialog; it must stay off (it drops the price "
                              "by itself). Switch it off on Poshmark, then requeue the item")
        self._state["smart_sell"] = "off"
        self._state["price_dialog"] = re.sub(r"\s+", " ", await dialog.inner_text())[:400]
        await SEL["dialog_done"](dialog).click()
        await dialog.wait_for(state="hidden", timeout=MENU_TIMEOUT_MS)
        await settle(page)

    async def _sku(self, page: Page, r: Render) -> None:
        """The SKU sits in the collapsed Additional Details: "show details" first. Cost price and other info stay
        empty."""
        box = self._found.get("sku") or SEL["sku"](page)
        if not await box.is_visible():
            await SEL["details_toggle"](page).first.click()
            try:
                await box.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
            except PlaywrightTimeout:
                box = await self._find(page, "sku")         # WO52 §2: by its label, else the model
        await box.fill(r.sku)

    # ---------------------------------------------------------------- helpers

    async def _wait(self, loc: Locator, what: str) -> None:
        try:
            await loc.first.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
        except PlaywrightTimeout:
            raise PosterError(f"{what} did not show") from None

    async def _pick(self, page: Page, items: Locator, want: str, *, loose: bool = False,
                    timeout_ms: int | None = None) -> tuple[ElementHandle | None, list[str]]:
        """The visible list element that is `want`, polling while the list renders, plus the texts on offer (for the
        owner's question). (None, texts) when it never shows."""
        timeout_ms = MENU_TIMEOUT_MS if timeout_ms is None else timeout_ms
        waited = 0
        while True:
            rows = await items.evaluate_all(_ITEMS_JS)
            options = list(dict.fromkeys(text.strip().splitlines()[0] for _, text, _ in rows if text.strip()))
            for i, (el_id, text, attrs) in enumerate(rows):
                if _is(want, el_id, text, attrs, loose):
                    # The list may re-render between reading it and taking the element (a type-ahead filtering as
                    # you type): take it only if it is still there and still the option, else read the list again.
                    try:
                        handle = await items.nth(i).element_handle(timeout=POLL_MS * 2)
                    except PlaywrightTimeout:
                        handle = None
                    if handle is not None and _is(want, *await handle.evaluate(_ITEM_JS), loose):
                        return handle, options
                    break
            if waited >= timeout_ms:
                return None, options
            await page.wait_for_timeout(POLL_MS)
            waited += POLL_MS

    async def _choose(self, page: Page, items: Locator, want: str, *, loose: bool = False,
                      timeout_ms: int | None = None) -> tuple[bool, list[str]]:
        """Find `want` among the visible `items` (_pick) and click it (_click): (clicked, the texts on offer). A list
        that re-renders between the find and the click detaches the element; that is tried once more."""
        for attempt in (1, 2):
            el, options = await self._pick(page, items, want, loose=loose, timeout_ms=timeout_ms)
            if el is None:
                return False, options
            try:
                await _click(el)
                return True, options
            except Exception as e:  # noqa: BLE001
                if attempt == 2 or "not attached" not in str(e):
                    raise
                await page.wait_for_timeout(POLL_MS)
        return False, []

    async def _remember(self, name: str, anchor: Locator) -> None:
        """Keep the element a dropdown shows its choice in, for read_back: its BEM root (class "dropdown"), else the
        anchor's parent. A handle, because the anchor's own text ("Select Category") is gone once a choice is made."""
        try:
            root = SEL["dropdown_root"](anchor)
            target = root if await root.count() else anchor.locator("xpath=..")
            self._roots[name] = await target.first.element_handle(timeout=MENU_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 — read_back then reports the field unreadable, which fails the diff
            self._roots[name] = None

    async def _root_text(self, name: str) -> str | None:
        el = self._roots.get(name)
        if el is None:
            return None
        try:
            text = re.sub(r"\s+", " ", await el.inner_text()).strip()
        except Exception:  # noqa: BLE001 — detached by a re-render: unreadable
            return None
        return text if len(text) <= ROOT_TEXT_MAX else None

    # ---------------------------------------------------------------- read back, diff

    async def read_back(self, page: Page) -> dict:
        async def value(key: str) -> str | None:
            loc = self._loc(page, key)                     # WO52 §2: a field a fallback found is read back too
            return await loc.first.input_value() if await loc.count() else None

        size = SEL["size_open"](page)
        return {
            "title": await value("title"),
            "description": await value("description"),
            "brand": await value("brand"),
            "price": await value("listing_price"),
            "original_price": await value("original_price"),
            "sku": await value("sku"),
            "photos": await SEL["photo_thumbs"](page).count() - self._state.get("thumb_baseline", 0),
            "category": await self._root_text("category"),
            "subcategory": await self._root_text("subcategory"),
            "size": re.sub(r"\s+", " ", await size.inner_text()).strip() if await size.count() else None,
            "condition": await self._root_text("condition"),
            "colors": await self._root_text("colors"),
            "smart_sell": self._state.get("smart_sell"),         # asserted off while the dialog was open
            "price_dialog": self._state.get("price_dialog"),     # recorded only, not diffed
            "cover_dialog": self._state.get("cover_dialog"),     # recorded only: None when Poshmark showed none
            "size_menu": self._state.get("size_menu"),           # recorded only: "Done" | "closed by itself"
        }

    def expected(self, r: Render) -> dict:
        """What the form must read back: the Render, with the poster's own choices where it had to guess (WO27)."""
        chosen = self.chosen
        brand = chosen["brand"] if "brand" in chosen else (self.aliases.spell(r.brand) if r.brand else r.brand)
        exp = {
            "title": r.title, "description": chosen.get("description", r.description), "brand": _straight(brand),
            "price": r.price,
            "original_price": r.original_price, "sku": r.sku, "photos": len(r.photos),
            "category": Contains(r.department, chosen.get("category", r.category)),
            "condition": Contains(CONDITION_TO_POSH[r.condition]),
            "smart_sell": "off",
        }
        if sub := chosen.get("subcategory", r.subcategory):
            exp["subcategory"] = Contains(sub)
        if choice := size_choice(r):
            exp["size"] = SizeShown(chosen.get("size", choice.button))     # "One Size" reads back as "OS" (WO45 f-up)
        if colors := chosen.get("colors", [c for c in r.colors if c][:2]):
            exp["colors"] = Contains(*colors)
        return exp

    # ---------------------------------------------------------------- leave, review, submit

    async def discard(self, page: Page) -> str | None:
        """Leave through the form's Cancel link and its "Save Draft" dialog ("Do you want to save this listing as a
        draft?"), pressing "Discard Changes", so no draft is left behind (the Mac's form stage, 2026-10-02). A Share
        Listing panel still open (a review, a cancelled publish) is closed first: its backdrop takes every click meant
        for the form. Anything short of a Discard click is reported."""
        try:
            await self._close_share_panel(page)
            dialog = SEL["cover_dialog"](page)           # WO45 follow-up: a failure inside the cover dialog (live, the
            if await dialog.count():                     # Marc Jacobs bag) left it open — its backdrop took the Cancel
                await SEL["cover_cancel"](dialog.first).first.click(timeout=LEAVE_TIMEOUT_MS)
                await dialog.first.wait_for(state="hidden", timeout=LEAVE_TIMEOUT_MS)
                self.notes.append("the cover dialog was still open: cancelled before leaving")
            button = SEL["discard"](page).first
            if not await button.is_visible():          # the review stage may have opened the dialog already
                await SEL["leave"](page).first.click(timeout=LEAVE_TIMEOUT_MS)
                await button.wait_for(state="visible", timeout=LEAVE_TIMEOUT_MS)
            await button.click()
            await page.wait_for_load_state("domcontentloaded")
        except Exception as e:  # noqa: BLE001
            return f"left the form without Poshmark's Discard dialog ({type(e).__name__}): check the closet's drafts"
        return None

    async def review(self, page: Page, r: Render, shots: Path) -> str | None:
        """Dry-run stage "review": press Next, record the Share Listing panel that slides up (a screenshot, the page's
        HTML and <item>-review.json with its buttons, tracked links, headings and labels), then ‹ Back. Only Next and
        ‹ Back are clicked here: never List This Item, never Promote My Closet or Connect Now."""
        await SEL["next"](page).click()
        panel = SEL["share_panel"](page)
        try:
            await panel.first.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
        except PlaywrightTimeout:
            pass                                       # recorded as it is; discard() still tries to leave
        await settle(page, 1.5, 2.5)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        await page.screenshot(path=str(shots / f"{r.sku}-{self.name}-{stamp}-review.png"), full_page=True)
        (shots / f"{r.sku}-review.html").write_text(await page.content(), encoding="utf-8")
        out = shots / f"{r.sku}-review.json"
        out.write_text(json.dumps(await page.evaluate(_RECORD_JS), indent=1), encoding="utf-8")
        try:
            await self._close_share_panel(page)
        except Exception as e:  # noqa: BLE001 — the record is written; discard() still tries to leave cleanly
            return f"review page recorded in {out.name}; could not close the Share Listing panel ({type(e).__name__})"
        await settle(page, 0.5, 1)
        return f"review page recorded in {out.name}"

    async def _close_share_panel(self, page: Page) -> None:
        """‹ Back on the Share Listing panel, then wait until it has slid away. Nothing to do when none is open."""
        panel = SEL["share_panel"](page)
        if not await panel.count():
            return
        await SEL["review_back"](page).first.click(timeout=LEAVE_TIMEOUT_MS)
        await panel.first.wait_for(state="hidden", timeout=LEAVE_TIMEOUT_MS)

    async def _check_share_panel(self, page: Page, r: Render) -> str:
        """Before List This Item: the panel shows this item's title and Promote My Closet is off (never touched). An
        unreadable toggle stops here, before anything is published. Returns the panel's text."""
        panel = SEL["share_panel"](page).first
        waited, text = 0, ""
        while True:                                    # WO37 (live: the UGG Tazz): read once its Promote part is drawn
            text = re.sub(r"\s+", " ", await panel.inner_text()).strip()
            if ("promote my closet" in _key(text) and _key(r.title)[:40] in _key(text)) or waited >= PANEL_WAIT_MS:
                break
            await page.wait_for_timeout(POLL_MS)
            waited += POLL_MS
        try:
            if _key(r.title)[:40] not in _key(text):
                raise PosterError("the Share Listing panel doesn't show this item's title")
            # WO45 (live 2026-10-18, the Free People set): the panel carries a SECOND toggle now — a Posh Party
            # ("Luxury Bags: Louis Vuitton, Mulberry, Goyard & More Posh Party") beside Promote My Closet, each in its
            # own line item with its heading. Promote My Closet is found by its heading; every toggle on the panel
            # must be off (a party or a promotion is never opted into): one that is on stops before List, with its name.
            lines = SEL["share_lines"](panel)
            if await lines.count():
                promote = SEL["share_line_toggle"](lines.filter(has_text=re.compile("Promote My Closet", re.I)))
                if await promote.count() != 1:
                    raise PosterError("can't find the Promote My Closet toggle in the Share Listing panel")
                for k in range(await lines.count()):
                    line = lines.nth(k)
                    box = SEL["share_line_toggle"](line)
                    if await box.count() and await box.first.is_checked():
                        name = re.sub(r"\s+", " ", await line.inner_text()).strip()[:80]
                        raise PosterError(f"'{name}' is on in the Share Listing panel; every toggle must stay off")
            else:                                          # the panel as recorded before (no line items)
                toggle = SEL["promote_toggle"](panel)
                n = await toggle.count()
                if n > 1:
                    raise PosterError(f"the Share Listing panel has {n} toggles: can't tell which is Promote My Closet")
                if n == 1 and await toggle.is_checked():
                    raise PosterError("Promote My Closet is on in the Share Listing panel; it must stay off")
                if n == 0 and not re.search(r"promote my closet off\b", _key(text)):
                    raise PosterError("can't tell whether Promote My Closet is off in the Share Listing panel")
        except PosterError as e:                       # the panel as it was, kept before ‹ Back takes it away
            try:
                shot = self._evidence("panel", r.sku)
                await page.screenshot(path=str(shot), full_page=True)
                shot.with_suffix(".html").write_text(await page.content(), encoding="utf-8")
            except Exception:  # noqa: BLE001 — the evidence is a help, never the failure
                pass
            raise PosterError(f"{e} (the panel read: {text[:240]!r})") from None
        return text

    async def submit(self, page: Page, mode: Mode) -> str | None:
        self.clicked = False                           # until the click that can't be undone, the form can be left
        needs = PUBLISH_NEEDS if mode == "publish" else DRAFT_NEEDS
        if missing := sorted(needs & UNVERIFIED):
            raise PosterError(f"the {mode} step is not recorded yet ({', '.join(missing)} UNVERIFIED in "
                              "post/poshmark.py); keep poster.dry_run on until it is")
        if mode == "draft":
            self.clicked = True
            await SEL["save_draft"](page).first.click()
            await page.wait_for_url(SEL["draft_saved"], timeout=60_000)
            return None
        return await self._publish(page)

    async def _publish(self, page: Page) -> str:
        """Next, the Share Listing panel checked, the owner's LIST (supervised), List This Item pressed exactly once,
        then everything after the click recorded and the new listing's address found."""
        r = self._render
        await SEL["next"](page).click()
        await self._wait(SEL["share_panel"](page), "the Share Listing panel")
        text = await self._check_share_panel(page, r)
        button = SEL["list_item"](page)
        if (n := await button.count()) != 1 or _key(await button.first.inner_text()) != "list this item":
            raise PosterError(f"the Share Listing panel's List This Item differs from the recording ({n} found)")
        if self.confirm is not None and not await self.confirm(r, text):
            raise Cancelled("not published: LIST wasn't typed")
        before, navigations, native, answers = page.url, [], [], []

        def on_navigated(frame) -> None:
            if frame == page.main_frame:
                navigations.append(frame.url)

        async def on_dialog(dialog) -> None:           # what Playwright does by default (dismiss), but recorded
            native.append({"type": dialog.type, "message": dialog.message[:300]})
            await dialog.dismiss()

        async def on_response(resp) -> None:           # WO53 §1: Poshmark's own answers to the click, read only
            try:
                if len(answers) >= 40 or "json" not in (resp.headers.get("content-type") or ""):
                    return
                ids = sorted(set(postcheck.HEX24.findall(await resp.text())))
            except Exception:  # noqa: BLE001 — an answer that can't be read names nothing
                return
            fresh = [i for i in ids if (postcheck.id_time(i) or 0) >= self._clicked_at - postcheck.ID_SKEW_S]
            answers.append({"url": resp.url[:200], "status": resp.status, "new_ids": fresh[:10]})
        page.on("framenavigated", on_navigated)
        page.on("dialog", on_dialog)
        self.clicked = True
        self._clicked_at = time.time()
        page.on("response", on_response)
        click_error = None
        try:
            await button.first.click()                 # exactly once, whatever happens next
        except Exception as e:  # noqa: BLE001 — it may still have gone through: watch, record, never click again
            click_error = f"{type(e).__name__}: {(str(e).strip().splitlines() or [''])[0][:200]}"
        return await self._after_list(page, r, before, navigations, native, click_error, answers)

    def _evidence(self, name: str, sku: str | None = None) -> Path:
        shot = self.shot or Path(f"{sku or (self._render.sku if self._render else 'item')}-{self.name}.png")
        return shot.with_name(f"{shot.stem}-{name}.png")

    def listing_address(self, url: str) -> str | None:
        return listing_address(url, self.base_url)

    def _listings(self, rows: list) -> dict[str, dict]:
        """The closet's listings by id, from _LINKS_JS rows: {"path", "slug", "titles"} (two links per tile)."""
        out: dict[str, dict] = {}
        for href, lid, alts, first in rows:
            m = SEL["listing_url"].fullmatch(urlparse(href).path.rstrip("/"))
            if not m or (lid and lid != m["id"]):
                continue
            e = out.setdefault(m["id"], {"path": m.group(0), "slug": m["slug"], "titles": set()})
            e["titles"] |= {_key(t) for t in [*alts, first] if t}
        return out

    def _ours(self, rows: list, r: Render, created: str | None) -> tuple[list[str], dict]:
        """This post's listing among the closet's: not there before the post (check_account), the tile shows this
        title AND the address carries a slug of this title, and it is the one Poshmark named (created_listing_id) —
        or, when Poshmark named none, an id created since the post started. Returns (the addresses, what was seen)."""
        listings = self._listings(rows)
        want, letters = _key(r.title), _letters(r.title)
        new = [lid for lid in listings if lid not in self._closet_before]
        titled = [lid for lid in new if want in listings[lid]["titles"] and _letters(listings[lid]["slug"]) == letters]
        if created:
            ours = [lid for lid in titled if lid == created]
        else:
            ours = [lid for lid in titled if _id_time(lid) >= self._started - ID_SKEW_S]
        seen = {"listings": len(listings), "new": new[:10], "new_with_this_title": titled,
                "created_listing_shown": created in listings if created else None}
        return [f"{self.base_url}{listings[lid]['path']}" for lid in ours], seen

    async def _poll_closet(self, page: Page, r: Render, created: str | None) -> tuple[str | None, dict]:
        """Reload the closet until this listing shows (CLOSET_POLL_MS, every CLOSET_EVERY_MS): Poshmark lands on
        /closet/<user> after List This Item, and the new listing was not there yet 5 s later (2026-10-03). The page
        Poshmark landed on is read first and then reloaded; any other landing is left alone and the closet is read in
        a new tab. Read only: nothing is clicked. Returns (the address or None, the record for <shot>-closet.json)."""
        closet = f"{self.base_url}/closet/{self.username}"
        landed = urlparse(page.url).path.rstrip("/") == f"/closet/{self.username}"
        tab = page if landed else await page.context.new_page()
        record: dict = {"created_listing_id": created, "listings_before": len(self._closet_before),
                        "landed_on_closet": landed, "polls": []}
        start = time.monotonic()
        try:
            while True:
                try:
                    if record["polls"] or not landed:
                        await tab.goto(closet)
                        await tab.wait_for_load_state("domcontentloaded")
                    try:
                        await SEL["closet_links"](tab).first.wait_for(state="attached", timeout=MENU_TIMEOUT_MS)
                    except PlaywrightTimeout:
                        pass
                    ours, seen = self._ours(await SEL["closet_links"](tab).evaluate_all(_LINKS_JS), r, created)
                except Exception as e:  # noqa: BLE001 — a reload that failed: try again on the next round
                    ours, seen = [], {"error": f"{type(e).__name__}"}
                record["polls"].append({"t_s": round(time.monotonic() - start, 1), **seen, "ours": ours})
                if len(ours) == 1:
                    others = [lid for lid in seen["new_with_this_title"] if not ours[0].endswith(lid)]
                    record["found"], record["other_new_with_this_title"] = ours[0], others
                    return ours[0], record
                if len(ours) > 1 or time.monotonic() - start >= CLOSET_POLL_MS / 1000:
                    return None, record                # several: never a guess; none: it may still be live
                await asyncio.sleep(CLOSET_EVERY_MS / 1000)
        finally:
            if tab is not page:
                await tab.close()

    async def _after_list(self, page: Page, r: Render, before: str, navigations: list[str], native: list[dict],
                          click_error: str | None, answers: list[dict] | None = None) -> str:
        """Watch the page after List This Item until it leaves the form (its address, the dialogs it shows), keep it
        all as evidence (<shot>-after-list.png/.html/.json), then find the new listing's address — WO53 §1, by
        Poshmark's own data wherever its page went: the page itself when it is a listing; else the listing id Poshmark
        named (its landing address ?created_listing_id=, or an id in its answers to the click) read on the public
        listing page; else the closet newest first (postcheck.find_poshmark) — looked at 10 s, 30 s and 1 min after
        the click (<shot>-verify.json). Nothing is clicked here. Not confirmed yet: PosterError "submitted —
        verifying" (the row turns 'verifying': looked at again later by the site's own data, never asked about)."""
        waited, left_at, dialogs = 0, None, []
        while waited < AFTER_LIST_MS and not self.listing_address(page.url) and not page.is_closed():
            try:
                for text in await SEL["any_dialog"](page).all_inner_texts():
                    text = re.sub(r"\s+", " ", text).strip()[:300]
                    if text and text not in dialogs:
                        dialogs.append(text)
            except Exception:  # noqa: BLE001 — the page is navigating: look again next time
                pass
            if "/create-listing" not in page.url:      # it left the form, for something that isn't a listing
                left_at = waited if left_at is None else left_at
                if waited - left_at >= LEFT_FORM_MS:
                    break
            await asyncio.sleep(THUMB_POLL_MS / 1000)
            waited += THUMB_POLL_MS
        created = _created_id([*navigations, page.url])
        self.created_id = created
        self.landing = postcheck.landing_kind("poshmark", page.url)
        record = {"url_before": before, "url_after": page.url, "created_listing_id": created,
                  "click_error": click_error, "navigations": navigations, "dialogs": dialogs, "native_dialogs": native,
                  "waited_ms": waited, "landing": self.landing, "answers": answers or []}
        try:
            record["page"] = await page.evaluate(_RECORD_JS)
        except Exception:  # noqa: BLE001
            pass
        await keep_evidence(page, self._evidence("after-list"), record)
        if url := self.listing_address(page.url):
            return url
        clicked = self._clicked_at or time.time()
        extra = [i for a in (answers or []) for i in a.get("new_ids") or [] if i != created]
        url, seen = await self._verify(r, created, extra, clicked)
        self._evidence("verify").with_suffix(".json").write_text(json.dumps(seen, indent=1, default=str),
                                                                 encoding="utf-8")
        if url:
            if seen.get("note"):
                self.notes.append(seen["note"])
            return url
        raised = f"the click raised {click_error}; " if click_error else ""
        named = f"Poshmark named it {created}" if created else "Poshmark named no listing"
        raise PosterError(f"submitted — verifying: {raised}the page went to {page.url}; {named}; "
                          f"{seen.get('why') or 'its pages did not show it yet'} — looked at "
                          f"{', '.join(f'{s} s' for s in postcheck.INLINE_S)} after the click; it is looked at again "
                          f"by Poshmark's own data")

    async def _verify(self, r: Render, created: str | None, extra: list[str], clicked: float) -> tuple[str | None, dict]:
        """WO53 §1: the looks made before the next item — postcheck.INLINE_S seconds after the click."""
        looks = []
        cover = postcheck.cover_matcher(r.photos[0] if r.photos else None)
        for at in postcheck.INLINE_S:
            wait = clicked + at - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            url, seen = await asyncio.to_thread(
                postcheck.find_poshmark, r.title, r.price, clicked, created=created, extra_ids=extra,
                user=self.username, held=self.held, cover=cover, get=self.public_get, base=self.base_url)
            looks.append({"at_s": at, **{k: v for k, v in seen.items() if k != "clicked"}})
            if url:
                return url, {"found": url, "how": seen.get("how"), "note": seen.get("note"), "looks": looks}
        last = looks[-1] if looks else {}
        return None, {"found": None, "why": last.get("why") or (
            "its listing page and the closet don't show it yet" if created else "the closet doesn't show it yet"),
            "looks": looks}

    async def find_live(self, ctx: BrowserContext, r: Render, since: float, created: str | None = None,
                        tries: int = 1) -> tuple[str | None, dict]:
        """This listing on Poshmark by Poshmark's own public data (WO53 §1, postcheck.find_poshmark): the id Poshmark
        named after the click (its listing page), else the closet newest first — our title at our price, created after
        `since` (epoch seconds, UTC); two such → the cover photo; never a guess. Read only, plain HTTP: no browser
        page, nothing clicked. Returns (the address or None, what was seen — "error" when it couldn't be read, which is
        never "absent")."""
        cover = postcheck.cover_matcher(r.photos[0] if r.photos else None)
        url, seen = await asyncio.to_thread(
            postcheck.find_poshmark, r.title, r.price, since, created=created, user=self.username, held=self.held,
            cover=cover, get=self.public_get, base=self.base_url)
        if seen.get("result") == "unknown":
            seen["error"] = seen.get("why") or "Poshmark's pages couldn't be read"
        return url, seen

    async def set_availability(self, ctx: BrowserContext, url: str, available: bool, probe: bool = False,
                               shots: Path | None = None) -> bool | None:
        """WO33 take-downs, reversible: the listing's Availability set to "Not For Sale" (`available` False) or back to
        "For Sale" (`thrift relist`) on its edit page, then Update — never a delete. Refused while the steps are
        UNVERIFIED. `probe`: the edit page opened, the control looked for, the page kept as evidence — nothing chosen,
        nothing saved (how the steps get recorded). Returns True when done, None when the listing is gone, False when
        the control didn't take."""
        if not probe and (missing := sorted(AVAILABILITY_NEEDS & UNVERIFIED)):
            raise PosterError(f"Poshmark's Availability isn't recorded yet ({', '.join(missing)} UNVERIFIED)")
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            raise PosterError(f"not a Poshmark listing address: {url!r}")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{m['id']}-poshmark-{stamp}-{'probe' if probe else 'availability'}.png"
        page = await ctx.new_page()
        try:
            resp = await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            if resp is not None and resp.status == 404:
                return None
            control = SEL["availability"](page).first
            try:
                await control.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
            except PlaywrightTimeout:
                label = await SEL["availability_label"](page).count()       # where to look in the kept HTML
                await keep_evidence(page, self.shot, {"url": url, "found": False, "label_on_page": bool(label)})
                return False
            if probe:
                await control.scroll_into_view_if_needed()
                await keep_evidence(page, self.shot, {"url": url, "found": True, "probe": True,
                                                      "text": (await control.inner_text())[:200]})
                return True
            await control.click()
            await SEL["availability_option"](page, "For Sale" if available else "Not For Sale").first.click()
            await SEL["update_listing"](page).first.click()
            saved = await self._save_edit(page, m["id"])
            state = await self._public_state(url, available)
            await keep_evidence(page, self.shot, {"url": url, "available": available, "saved": saved, "public": state})
            # WO33 D3: the public listing confirms it — not for sale after a take-down, for sale after a relist; an
            # unreadable public page is taken as done (the evidence shows it) rather than pressing Update again.
            return state is None or state == available
        finally:
            await page.close()

    async def delete_listing(self, ctx: BrowserContext, url: str, practice: bool = False, expect: dict | None = None,
                             confirm_text: str | None = None, shots: Path | None = None) -> dict:
        """WO71, the 30-day relist: the listing DELETED from its edit page (its likes are lost — the owner accepted
        that), so it can be posted again as new.
        - `practice`: Delete Listing clicked, the dialog it opens recorded ({"text", "buttons"}), its Cancel pressed,
          the dialog gone — nothing deleted. The record is what a real delete is held to.
        - a real delete (`expect`: the practice run's record, `confirm_text`: its one delete button): the dialog must
          show exactly the recorded buttons — else its Cancel is pressed and `dialog_differs` says so; then that ONE
          button is pressed ONCE. Whether the listing is gone is the caller's to read from Poshmark's public page.
        {"window", "closed", "pressed", "gone" (the edit page answered 404), "dialog_differs", "no_dialog", "error",
        "shot"}. Never pressed twice; never anything but the dialog's own cancel or the recorded button."""
        from thrift_agent.relistsites import CANCEL_WORDS
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            raise PosterError(f"not a Poshmark listing address: {url!r}")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{m['id']}-poshmark-{stamp}-delete{'-practice' if practice else ''}.png"
        out: dict = {"window": {}, "closed": False, "pressed": False, "gone": False, "shot": str(self.shot)}
        norm = lambda t: " ".join(str(t or "").split()).lower()      # noqa: E731
        page = await ctx.new_page()
        try:
            resp = await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            if resp is not None and resp.status == 404:
                return {**out, "gone": True}
            link = SEL["delete_link"](page).first
            try:
                await link.wait_for(state="visible", timeout=UPDATE_TIMEOUT_MS)
            except PlaywrightTimeout:
                await keep_evidence(page, self.shot, {"url": url, "found": False, "what": "Delete Listing"})
                return {**out, "error": "no Delete Listing on the edit page"}
            await link.scroll_into_view_if_needed()
            await link.click()
            dialog = SEL["delete_dialog"](page).last
            try:
                await dialog.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
            except PlaywrightTimeout:
                await keep_evidence(page, self.shot, {"url": url, "dialog": False, "page_url": page.url})
                return {**out, "no_dialog": True, "error": "no dialog came up after Delete Listing"}
            buttons = SEL["dialog_buttons"](dialog)
            texts = [t for t in [" ".join((await buttons.nth(i).inner_text()).split())
                                 for i in range(await buttons.count())] if t]
            out["window"] = {"text": " ".join((await dialog.inner_text()).split())[:300], "buttons": texts}
            await keep_evidence(page, self.shot, {"url": url, "window": out["window"], "practice": practice})

            async def press(text: str) -> bool:
                hits = [i for i in range(await buttons.count())
                        if norm(await buttons.nth(i).inner_text()) == norm(text)]
                if len(hits) != 1:
                    return False
                await buttons.nth(hits[0]).click()
                return True

            async def cancel() -> bool:
                for t in texts:
                    if norm(t) in CANCEL_WORDS and await press(t):
                        try:
                            await dialog.wait_for(state="hidden", timeout=MENU_TIMEOUT_MS)
                            return True
                        except PlaywrightTimeout:
                            return False
                return False
            if practice:
                out["closed"] = await cancel()
                if not out["closed"]:
                    out["error"] = "no Cancel in the dialog, or it didn't close"
                return out
            want = sorted(norm(b) for b in (expect or {}).get("buttons") or [])
            if not confirm_text or not want or sorted(norm(t) for t in texts) != want:
                out["closed"] = await cancel()
                return {**out, "dialog_differs": True,
                        "error": f"its buttons are {texts}; the practice run recorded {(expect or {}).get('buttons')}"}
            if not await press(confirm_text):
                out["closed"] = await cancel()
                return {**out, "dialog_differs": True, "error": f"no single '{confirm_text}' button in the dialog"}
            out["pressed"] = True
            try:
                await page.wait_for_url(lambda u: "/edit-listing/" not in u, timeout=UPDATE_TIMEOUT_MS)
            except PlaywrightTimeout:
                pass                                   # the public page decides (the caller reads it)
            await keep_evidence(page, self.shot.with_name(self.shot.stem + "-after.png"),
                                {"url": url, "pressed": confirm_text, "page_url": page.url})
            return out
        finally:
            await page.close()

    BUNDLES_URL = "{base}/bundles/sell"           # WO71, recorded live 2026-11-27: the buyers' bundles of her items
    BUNDLES_FOR_S = 600                            # one read of them serves every look for 10 minutes
    BUNDLE_SCROLLS = 15                            # the page loads the rest as it is scrolled

    async def bundled_listings(self, ctx: BrowserContext) -> dict:
        """WO71: the listings of hers that sit in a buyer's bundle — Poshmark's own "Bundles" page (/bundles/sell),
        READ in pages of its own: nothing clicked or typed. Recorded live 2026-11-27:
        - its state `$_bundles.bundles.sell.<her user id>` = {"data": [one story a bundle: {"story_type":
          "bundles_…", "content": {"count": <its items>, "data": [<listing>{"id", "creator_id"}, …]},
          "footer_object": {"target": {"data": {"bundle_id"}, "url"}}}], "more": {"total", "next_max_id"}};
          scrolled, the page fetches the next ones (`vm-rest/users/<her id>/bundles/sales?request=…`);
        - a bundle of several items is drawn with only some of them (17 of 40 that day) — each such bundle is read
          on its OWN page (`/bundles/<its id>`): her listings in it, taken only when they are exactly as many as the
          bundle counts and include the ones already drawn.
        The list is read in full only when Poshmark's own paging says it ended (a "more" without a next page), and
        every bundle in full. {"ids", "bundles", "complete", "short", "unresolved", "pages": [what each bundle page
        showed], …} | {"error"}. No buyer's name is kept; only listing and bundle ids are read."""
        from thrift_agent.orders import parse_state
        raw: list[tuple] = []                     # (its bundle id or None, its listing ids, its own count, its page)
        mores: list[dict] = []                    # every "more" the list gave, in order: the last says if it ended
        seen: list[str] = []                      # the JSON the page itself fetched while read (address shapes)
        pending: list[asyncio.Future] = []
        seller = None

        def take(obj) -> None:
            if isinstance(obj, dict):
                if isinstance(obj.get("more"), dict):
                    mores.append(obj["more"])
                if str(obj.get("story_type") or "").startswith("bundles") and isinstance(obj.get("content"), dict):
                    content = obj["content"]
                    posts = [p for p in content.get("data") or [] if isinstance(p, dict) and p.get("id")]
                    key = _found(obj, "bundle_id")
                    page_url = _found(obj.get("footer_object"), "url")
                    raw.append((str(key) if key is not None else None, {str(p["id"]) for p in posts},
                                content.get("count") if isinstance(content.get("count"), int) else None,
                                page_url if isinstance(page_url, str) and "/bundle" in page_url else None))
                    return
                for v in obj.values():
                    take(v)
            elif isinstance(obj, list):
                for v in obj:
                    take(v)

        async def grab(resp) -> None:
            try:
                if resp.request.resource_type in ("xhr", "fetch") and "json" in (resp.headers.get("content-type") or ""):
                    if "poshmark.com" in resp.url:
                        from thrift_agent.orders import shape
                        seen.append(shape(resp.url))
                    if "/bundles/" in resp.url:
                        take(await resp.json())
            except Exception:  # noqa: BLE001 — a body that can't be read is only not counted
                pass

        def ended() -> bool:                      # Poshmark's own paging: the last page names no next one
            return bool(mores) and not mores[-1].get("next_max_id")

        page = await ctx.new_page()
        page.on("response", lambda resp: pending.append(asyncio.ensure_future(grab(resp))))
        try:
            resp = await page.goto(self.BUNDLES_URL.format(base=self.base_url))
            await page.wait_for_load_state("domcontentloaded")
            if resp is None or resp.status != 200:
                return {"error": f"Poshmark's Bundles page answered {resp.status if resp else 'nothing'}"}
            if "/login" in page.url:
                raise AccountBlocked("Poshmark's Bundles page asks for a sign-in", page="login")
            try:
                state = parse_state(await poshread.served(resp, page))
            except ValueError:
                return {"error": "Poshmark's Bundles page carries no state"}
            sell = ((state.get("$_bundles") or {}).get("bundles") or {}).get("sell")
            if not isinstance(sell, dict) or not sell:
                return {"error": "Poshmark's Bundles page has no buyers' bundles part ($_bundles.bundles.sell)"}
            seller = str(next(iter(sell)))        # her own user id: the listings of a bundle page that are hers
            take(sell)
            first = len(raw)

            def progress() -> tuple:
                return len(raw), len(mores)
            for _ in range(self.BUNDLE_SCROLLS):
                if ended():
                    break
                had = progress()
                await page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                await page.mouse.wheel(0, 20000)
                await page.wait_for_timeout(1500)
                await asyncio.gather(*pending, return_exceptions=True)
                if progress() == had:
                    await page.wait_for_timeout(1500)
                    await asyncio.gather(*pending, return_exceptions=True)
                    if progress() == had:
                        break
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            await page.close()
        found = bundles_of([r[:3] for r in raw])
        report: list[dict] = []
        whole: list[tuple] = []                   # (its listing ids, its count[, read on its own page])
        for ids_, n, keys in found:
            if n <= len(ids_):
                whole.append((ids_, n))
                continue
            # its own page: /bundles/<its id> (the owner's word, 2026-11-27) — live, 17 bundles were drawn with no
            # listing at all ("count": 1, its item not drawn)
            address = f"/bundles/{keys[0]}" if keys else None
            got = await self._bundle_page(ctx, address, seller) if address else {"error": "no id for it"}
            took = bundle_items(got, ids_, n)
            report.append({"count": n, "drawn": len(ids_), "found": len(got.get("ids") or ()),
                           "in_bundle_part": len(got.get("in_bundle") or ()), "taken": took is not None,
                           "empty": took == set(), "part": got.get("part"), "part_keys": got.get("part_keys"),
                           "part_listings": got.get("part_listings"), "others": got.get("others"),
                           "where": got.get("where"), "http": got.get("http"), "error": got.get("error")})
            whole.append((took if took is not None else ids_, n, took is not None))
        ids = set().union(*(w[0] for w in whole)) if whole else set()
        unresolved = sum(1 for w in whole if len(w) == 3 and not w[2])
        return {"ids": ids, "bundles": len(found), "complete": ended() and unresolved == 0, "ended": ended(),
                "first": first, "stories": len(raw), "with_id": sum(1 for r in raw if r[0] is not None),
                "short": len(report), "unresolved": unresolved, "pages": report[:20],
                "total": next((m.get("total") for m in mores if isinstance(m.get("total"), int)), None),
                "seen": sorted(set(seen))[:20]}

    async def _bundle_page(self, ctx: BrowserContext, address: str, seller: str | None) -> dict:
        """One buyer's bundle on its own page, READ: her listings on it — every listing object of the page's state and
        of the JSON it receives whose creator is her ({"ids"}), and those found under a part named for the bundle
        ({"in_bundle"}: the page may also suggest more of her closet). {"ids", "in_bundle", "where", "http"} |
        {"error"}."""
        from thrift_agent.orders import parse_state
        found: dict[str, set] = {}                # listing id → the paths it was found under

        def walk(obj, path: str, depth: int = 0) -> None:
            if depth > 12:
                return
            if isinstance(obj, dict):
                lid = obj.get("id")
                if isinstance(lid, str) and re.fullmatch(r"[0-9a-f]{24}", lid) and \
                        ("inventory" in obj or "price_amount" in obj or "cover_shot" in obj) and \
                        (seller is None or str(obj.get("creator_id") or "") == seller):
                    found.setdefault(lid, set()).add(path)
                    return
                for k, v in obj.items():
                    walk(v, f"{path}.{k}", depth + 1)
            elif isinstance(obj, list):
                for v in obj:
                    walk(v, f"{path}[]", depth + 1)
        pending: list[asyncio.Future] = []

        async def grab(resp) -> None:
            try:
                if resp.request.resource_type in ("xhr", "fetch") and "poshmark.com/vm-rest/" in resp.url and \
                        "json" in (resp.headers.get("content-type") or ""):
                    walk(await resp.json(), "json")
            except Exception:  # noqa: BLE001
                pass
        url = address if address.startswith("http") else f"{self.base_url}{address}"
        if urlparse(url).netloc != urlparse(self.base_url).netloc or "/bundle" not in urlparse(url).path:
            return {"error": "not a bundle page of Poshmark's"}
        page = await ctx.new_page()
        page.on("response", lambda resp: pending.append(asyncio.ensure_future(grab(resp))))
        try:
            resp = await page.goto(url)
            await page.wait_for_load_state("domcontentloaded")
            await page.wait_for_timeout(1500)
            if resp is None or resp.status != 200:
                return {"error": f"answered {resp.status if resp else 'nothing'}", "http": resp.status if resp else None}
            if "/login" in page.url:
                raise AccountBlocked("Poshmark's bundle page asks for a sign-in", page="login")
            part = None
            try:
                state = parse_state(await poshread.served(resp, page))
                walk(state, "state")
                part = (state.get("$_bundle") or {}).get("bundle") if isinstance(state.get("$_bundle"), dict) else None
            except ValueError:
                pass
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            await page.close()
        where = sorted({re.sub(r"\[\]", "", p.split(".data")[0])[:60] for paths in found.values() for p in paths})[:6]
        return {"ids": set(found), "in_bundle": {lid for lid, paths in found.items()
                                                 if any("bundle" in p.lower() for p in paths)},
                "where": where, "http": resp.status,
                # the bundle's own part of the page (live: `$_bundle.bundle`): there, and how many listing objects
                # of ANYONE it holds — an empty bundle is one whose part is there and lists none
                "part": isinstance(part, dict) and bool(part), "part_keys": sorted(part)[:30] if isinstance(part, dict)
                else None, "part_listings": _listing_objects(part) if isinstance(part, dict) else None,
                # what the part's listing-shaped objects that aren't hers are: their keys and where (never a value)
                "others": _others(part, seller) if isinstance(part, dict) else None}

    async def in_bundle(self, ctx: BrowserContext, url: str) -> bool | None:
        """WO71: does a buyer's bundle hold this listing? True / False — None when that can't be told (the page
        couldn't be read, or not every bundle was: never taken as "no"). One read serves every look for 10 min."""
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None or ctx is None:
            return None
        cached = getattr(self, "_bundles", None)
        if cached is None or time.monotonic() - cached[0] > self.BUNDLES_FOR_S:
            cached = (time.monotonic(), await self.bundled_listings(ctx))
            self._bundles = cached
        got = cached[1]
        if got.get("error"):
            return None
        if m["id"] in got["ids"]:
            return True
        return False if got.get("complete") else None

    async def read_price(self, ctx: BrowserContext | None, url: str) -> dict:
        """WO41: the listing's price as Poshmark shows it publicly — {"price"} or {"unavailable"} or {"error"}."""
        state, price = await asyncio.to_thread(PUBLIC_PAGE, url)
        if state is False:
            return {"unavailable": "Not For Sale, sold or gone", "price": price}
        if state is None or price is None:
            return {"error": "the public listing couldn't be read"}
        return {"price": price}

    async def set_price(self, ctx: BrowserContext, url: str, old: float, new: float, dry: bool = False,
                        shots: Path | None = None, go=None, fields: dict | None = None) -> dict:
        """WO41: the listing's price from `old` to `new` on its edit page — the Listing Price field (its dialog when it
        opens one: the listing price only; Smart Sell must be off, never toggled), read back, then Update and the Share
        Listing panel's List This Item for THIS edit (WO40), pressed once — never in a dry run, and only when `go()`
        says yes (a sale that arrived meanwhile stops it). Then the public listing is read until it shows `new`.
        {"ok", "saved", "live_price", "mismatch", "error", "shot"}."""
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            raise PosterError(f"not a Poshmark listing address: {url!r}")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{m['id']}-poshmark-{stamp}-price{'-dry' if dry else ''}.png"
        out: dict = {"ok": False, "saved": False, "shot": str(self.shot)}
        page = await ctx.new_page()
        try:
            resp = await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            if resp is not None and resp.status == 404:
                return {**out, "error": "the edit page is gone (404)"}
            box = SEL["listing_price"](page).first
            try:
                await box.wait_for(state="visible", timeout=UPDATE_TIMEOUT_MS)
            except PlaywrightTimeout:
                await keep_evidence(page, self.shot, {"url": url, "found": False})
                return {**out, "error": "no Listing Price field on the edit page"}
            before = _money(await box.input_value())
            out["price_before"] = before
            if before is None or float(before) != float(old):
                await keep_evidence(page, self.shot, {"url": url, "price_before": before, "expected": old})
                return {**out, "mismatch": before}
            await box.click()
            dialog = SEL["price_dialog"](page)
            try:
                await dialog.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
            except PlaywrightTimeout:
                dialog = None                         # no dialog on this page: the field itself
            if dialog is not None:
                await _type(SEL["dialog_listing_price"](page), str(int(new) if float(new).is_integer() else new))
                smart_sell = SEL["dialog_smart_sell"](dialog)
                if await smart_sell.count() == 1 and await smart_sell.is_checked():
                    await keep_evidence(page, self.shot, {"url": url, "smart_sell": "on"})
                    return {**out, "error": "Smart Sell is on in the Listing Price dialog: nothing saved"}
                out["dialog"] = re.sub(r"\s+", " ", await dialog.inner_text())[:400]
                await SEL["dialog_done"](dialog).click()
                await dialog.wait_for(state="hidden", timeout=MENU_TIMEOUT_MS)
            else:
                await box.fill(str(int(new) if float(new).is_integer() else new))
            await settle(page)
            after = _money(await box.input_value())
            out["price_typed"] = after
            await keep_evidence(page, self.shot, {"url": url, "price_before": before, "price_typed": after,
                                                  "dry": dry, "dialog": out.get("dialog")})
            if after is None or float(after) != float(new):
                return {**out, "error": f"the Listing Price reads {after} after typing {new}: nothing saved"}
            if dry:
                return {**out, "ok": True}           # filled in, never saved: the page is closed as it is
            if go is not None and not go():
                return {**out, "error": "stopped before Save"}
            await SEL["update_listing"](page).first.click()
            out["saved"] = True
            out["save"] = await self._save_edit(page, m["id"])
            end = time.monotonic() + PUBLIC_CHECK_S * 3
            while True:
                state, price = await asyncio.to_thread(PUBLIC_PAGE, url)
                if price is not None and float(price) == float(new) or time.monotonic() >= end:
                    break
                await asyncio.sleep(PUBLIC_EVERY_S)
            out["live_price"] = price
            await keep_evidence(page, self.shot.with_name(self.shot.stem + "-after.png"),
                                {"url": url, "save": out["save"], "public_price": price, "public_for_sale": state})
            return {**out, "ok": price is not None and float(price) == float(new)}
        finally:
            await page.close()

    async def set_brand(self, ctx: BrowserContext, url: str, payload: dict, dry: bool = False,
                        shots: Path | None = None, go=None) -> dict:
        """WO52 §0/§1: the listing's brand on its edit page — the brand box cleared and our names tried in order, as the
        create form does (`_brand`: the brand, the label's text, aliases, then the parent of a sub-line — "Zara TRF
        Collection" → Zara); nothing else touched; the box read back; then — never in a dry run, and only when `go()`
        says yes — Update and the Share Listing panel's List This Item for THIS edit (WO40), pressed once; then the
        public listing's JSON read until it shows the brand. {"ok", "saved", "seen", "live", "error", "shot"}."""
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            raise PosterError(f"not a Poshmark listing address: {url!r}")
        r = Render.model_validate(payload["render"])
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{r.sku}-poshmark-{stamp}-brand{'-dry' if dry else ''}.png"
        out: dict = {"ok": False, "saved": False, "shot": str(self.shot)}
        self._roots, self._state, self._render, self.chosen, self.guesses = {}, {}, r, {}, []
        names = brands.candidates(r.brand, r.brand_label, self.aliases)
        page = await ctx.new_page()
        try:
            resp = await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            if resp is not None and resp.status == 404:
                return {**out, "error": "the edit page is gone (404)"}
            box = SEL["brand"](page).first
            try:
                await box.wait_for(state="visible", timeout=UPDATE_TIMEOUT_MS)
            except PlaywrightTimeout:
                await keep_evidence(page, self.shot, {"url": url, "found": False})
                return {**out, "error": "no brand field on the edit page"}
            await box.click()
            # live 2026-11-01: the warning came at the click, at the first keystroke or at the pick, depending on the
            # listing — provoked before the search (one character typed), answered, the box cleared
            if not await self._brand_warning(page, out, 4000):
                await box.type("a")
                await self._brand_warning(page, out, 3000)
            await box.fill("")
            try:
                await self._brand(page, r, in_text=False)   # a live listing's text is never changed by a brand edit
            except PosterError as e:
                await keep_evidence(page, self.shot, {"url": url, "error": str(e)})
                return {**out, "error": f"{e}: nothing saved"}
            await settle(page)
            await self._brand_warning(page, out, 4000)   # live: it comes once a brand is picked, over Update
            shown = await box.input_value()
            out["seen"] = {"brand": shown}
            out["guesses"] = list(self.guesses)
            await keep_evidence(page, self.shot, {"url": url, "names": names, "seen": out["seen"], "dry": dry})
            if not any(_key(n) == _key(shown) or brands.extends(n, shown) for n in names):
                return {**out, "error": f"the brand box reads '{shown}' (ours: {', '.join(names)}): nothing saved"}
            if dry:
                return {**out, "ok": True}
            if go is not None and not go():
                return {**out, "error": "stopped before Save"}
            await SEL["update_listing"](page).first.click()
            out["saved"] = True
            out["save"] = await self._save_edit(page, m["id"])
            from thrift_agent.crosslist import poshmark_listing
            end = time.monotonic() + PUBLIC_CHECK_S * 3
            live = None
            while True:
                live = await asyncio.to_thread(poshmark_listing, url)
                if (live and _key(live.get("brand") or "") == _key(shown)) or time.monotonic() >= end:
                    break
                await asyncio.sleep(PUBLIC_EVERY_S)
            out["live"] = live
            out["ok"] = bool(live and _key(live.get("brand") or "") == _key(shown))
            out["note"] = f"the public page shows brand {live.get('brand') if live else None}"
            if not out["ok"]:
                out["error"] = f"saved; the public page shows brand {live.get('brand') if live else None}"
            return out
        finally:
            try:
                await page.close()
            except Exception:  # noqa: BLE001
                pass

    async def brand_known(self, ctx: BrowserContext, r: Render) -> tuple[str | None, str | None]:
        """WO59 §5: does Poshmark's brand list have this brand now? Looked for on a NEW create-listing form — the
        category picked (as a listing would), the brand searched with our names (`_brand`, the text left alone) — and
        the form left through Discard: no listing is touched, so none of a listing's three brand edits is spent on a
        look. (Poshmark's name for it or None, a note when the form couldn't be left through its Discard dialog)."""
        self._roots, self._state, self._render, self.chosen, self.guesses = {}, {}, r, {}, []
        page = await ctx.new_page()
        try:
            await page.goto(self.create_url)
            await page.wait_for_load_state("domcontentloaded")
            await self._category(page, r)
            await self._brand(page, r, in_text=False)
            found = self.chosen.get("brand") or None
            left = await self.discard(page)
            return found, left
        finally:
            try:
                await page.close()
            except PlaywrightError:
                pass

    async def _brand_warning(self, page: Page, out: dict, timeout_ms: int) -> bool:
        """WO52 §0 (live 2026-11-01, the Zara jacket): Poshmark's edit page asks once a brand is picked — "You are
        allowed to edit the brand on your listing 3 times. Do you want to continue?" [No] [Yes] — and its backdrop
        covers Update until answered. Our authorized brand change: Yes, the only button in THAT dialog (by its text —
        never a Save, a Delete or another dialog's button)."""
        warn = page.locator("[data-test=modal-container]:visible").filter(has_text=BRAND_EDITS_TEXT)
        try:
            await warn.first.wait_for(state="visible", timeout=timeout_ms)
        except PlaywrightTimeout:
            return False
        out["brand_edit_warning"] = (await warn.first.inner_text())[:200]
        await warn.first.get_by_role("button", name="Yes", exact=True).click()
        try:
            await warn.first.wait_for(state="hidden", timeout=5000)
        except PlaywrightTimeout:
            pass
        return True

    async def set_category(self, ctx: BrowserContext, url: str, payload: dict, dry: bool = False,
                           shots: Path | None = None, go=None) -> dict:
        """WO43: the listing's department / category / subcategory — and its size on the new department's menu — on
        its edit page: the same category menu as the create form (`_category`: department, category, subcategory),
        the size menu (`_size`), the form read back (the category root's text must name the department and the
        category, the size field the size); then — never in a dry run, and only when `go()` says yes — Update and the
        Share Listing panel's List This Item for THIS edit (WO40), pressed once; then the public listing's own JSON is
        read until it shows the new department. {"ok", "saved", "seen", "live", "error", "shot"}."""
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            raise PosterError(f"not a Poshmark listing address: {url!r}")
        r = Render.model_validate(payload["render"])
        want = payload.get("want") or {}
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{r.sku}-poshmark-{stamp}-category{'-dry' if dry else ''}.png"
        out: dict = {"ok": False, "saved": False, "shot": str(self.shot)}
        self._roots, self._state, self._render, self.chosen, self.guesses = {}, {}, r, {}, []
        page = await ctx.new_page()
        try:
            resp = await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            if resp is not None and resp.status == 404:
                return {**out, "error": "the edit page is gone (404)"}
            trigger = SEL["category_open_edit"](page).first
            try:
                await trigger.wait_for(state="visible", timeout=UPDATE_TIMEOUT_MS)
            except PlaywrightTimeout:
                await keep_evidence(page, self.shot, {"url": url, "found": False})
                return {**out, "error": "no category field on the edit page"}
            try:
                await self._category(page, r, trigger)        # department → category → subcategory
                await self._size(page, r)                     # the new department's size menu
            except (Skipped, PosterError) as e:
                await keep_evidence(page, self.shot, {"url": url, "error": str(e)})
                return {**out, "error": f"{e}: nothing saved"}
            await settle(page)
            seen = await self.read_back(page)
            out["seen"] = {k: seen.get(k) for k in ("category", "subcategory", "size")}
            out["guesses"] = list(self.guesses)
            await keep_evidence(page, self.shot, {"url": url, "want": want, "seen": out["seen"], "dry": dry,
                                                  "guesses": self.guesses})
            category_text = str(seen.get("category") or "")
            if not (Contains(r.department, r.category).matches(category_text)
                    and (not r.subcategory or Contains(self.chosen.get("subcategory") or r.subcategory)
                         .matches(str(seen.get("subcategory") or "")))
                    and (not want.get("size") or Contains(str(want["size"])).matches(str(seen.get("size") or "")))):
                return {**out, "error": f"the edit page reads {out['seen']} after picking {want}: nothing saved"}
            if dry:
                return {**out, "ok": True}
            if go is not None and not go():
                return {**out, "error": "stopped before Save"}
            await SEL["update_listing"](page).first.click()
            out["saved"] = True
            out["save"] = await self._save_edit(page, m["id"])
            from thrift_agent.crosslist import poshmark_listing
            end = time.monotonic() + PUBLIC_CHECK_S * 3
            live = None
            while True:
                live = await asyncio.to_thread(poshmark_listing, url)
                if (live and (live.get("department") or "").lower() == r.department.lower()
                        and _key(live.get("category") or "") == _key(r.category)) or time.monotonic() >= end:
                    break
                await asyncio.sleep(PUBLIC_EVERY_S)
            out["live"] = live
            await keep_evidence(page, self.shot.with_name(self.shot.stem + "-after.png"),
                                {"url": url, "save": out["save"], "live": live})
            out["ok"] = bool(live and (live.get("department") or "").lower() == r.department.lower()
                             and _key(live.get("category") or "") == _key(r.category))
            if out["ok"]:
                out["note"] = f"the public page shows {live.get('department')} › {live.get('category')}" \
                              + (f" › {live.get('subcategory')}" if live.get("subcategory") else "")
            return out
        finally:
            await page.close()

    async def set_photos(self, ctx: BrowserContext, url: str, payload: dict, dry: bool = False,
                         shots: Path | None = None, go=None) -> dict:
        """WO45 §6: photos added to a live listing on its edit page (the owner's authorization: "adding missing photos
        to live listings through the edit pages, changing nothing else") — `payload["files"]` set on the edit page's
        file input after its photos (`had` of them), each dialog Poshmark opens applied with its default crop (the cover
        dialog's one-photo form), the filled tiles counted (had + add); then — never in a dry run, and only when `go()`
        says yes — Update and the Share Listing panel's List This Item for THIS edit (WO40), pressed once; then the
        public listing's JSON read until it shows that many photos. {"ok", "saved", "seen", "live", "error", "shot"}."""
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            raise PosterError(f"not a Poshmark listing address: {url!r}")
        files = [str(f) for f in payload.get("files") or []]
        had, add = int(payload.get("had") or 0), len(files)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{m['id']}-poshmark-{stamp}-photos{'-dry' if dry else ''}.png"
        out: dict = {"ok": False, "saved": False, "shot": str(self.shot)}
        if not files:
            return {**out, "error": "no photos to add"}
        self._state = {}
        page = await ctx.new_page()
        try:
            resp = await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            if resp is not None and resp.status == 404:
                return {**out, "error": "the edit page is gone (404)"}
            tiles = SEL["edit_tiles"](page)
            try:
                await tiles.first.wait_for(state="visible", timeout=UPDATE_TIMEOUT_MS)
            except PlaywrightTimeout:
                await keep_evidence(page, self.shot, {"url": url, "found": False})
                return {**out, "error": "no photo tiles on the edit page"}
            before = await tiles.count()
            if before >= had + add:
                await keep_evidence(page, self.shot, {"url": url, "before": before, "had": had, "add": add})
                return {**out, "ok": True, "saved": True, "seen": {"before": before},
                        "note": f"the edit page already shows {before} photos"}
            box = SEL["edit_photo_input"](page)
            if not await box.count():
                await keep_evidence(page, self.shot, {"url": url, "before": before, "input": False})
                return {**out, "error": "no photo input on the edit page: nothing saved"}
            await box.first.set_input_files(files)
            want, waited = before + add, 0
            while True:
                dialog = SEL["cover_dialog"](page)
                if await dialog.count():                  # the photo's crop dialog (one photo: no title) — Apply
                    self._state = {}
                    await self._apply_cover(page, dialog, 1)
                    continue
                other = SEL["any_dialog"](page)
                if await other.count():
                    text = re.sub(r"\s+", " ", await other.first.inner_text()).strip()
                    await keep_evidence(page, self.shot, {"url": url, "dialog": text[:200]})
                    return {**out, "error": f"a dialog that isn't recorded opened after the upload: '{text[:120]}': "
                                            "nothing saved"}
                if await tiles.count() >= want or waited >= THUMB_TIMEOUT_MS:
                    break
                await page.wait_for_timeout(THUMB_POLL_MS)
                waited += THUMB_POLL_MS
            await settle(page, 1, 2)
            after = await tiles.count()
            out["seen"] = {"before": before, "after": after, "had": had, "add": add}
            await keep_evidence(page, self.shot, {"url": url, **out["seen"], "dry": dry})
            if after < want:
                return {**out, "error": f"the edit page shows {after} photos after adding {add} to {before}: nothing saved"}
            if dry:
                return {**out, "ok": True}
            if go is not None and not go():
                return {**out, "error": "stopped before Save"}
            await SEL["update_listing"](page).first.click()
            out["saved"] = True
            out["save"] = await self._save_edit(page, m["id"])
            from thrift_agent.crosslist import poshmark_listing
            end, live = time.monotonic() + PUBLIC_CHECK_S * 3, None
            while True:
                live = await asyncio.to_thread(poshmark_listing, url)
                if (live and live.get("photos") is not None and int(live["photos"]) >= want) or time.monotonic() >= end:
                    break
                await asyncio.sleep(PUBLIC_EVERY_S)
            out["live"] = live
            await keep_evidence(page, self.shot.with_name(self.shot.stem + "-after.png"),
                                {"url": url, "save": out["save"], "live": live})
            out["ok"] = bool(live and live.get("photos") is not None and int(live["photos"]) >= want)
            if out["ok"]:
                out["note"] = f"the public page shows {live['photos']} photos"
            return out
        finally:
            await page.close()

    async def set_text(self, ctx: BrowserContext, url: str, payload: dict, dry: bool = False,
                       shots: Path | None = None, go=None) -> dict:
        """WO50: the listing's title and/or description changed on its edit page — nothing else. The page must still show
        the text we posted (`expect_title` / `expect_description`: a title she changed by hand is never overwritten —
        {"mismatch"}), the new text typed and read back, then Update and the Share Listing panel's List This Item for
        THIS edit (WO40) once — never in a dry run, and only when `go()` says yes; then the public listing is read
        until it shows the new title. {"ok", "saved", "mismatch", "error", "shot", "live_title"}."""
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            raise PosterError(f"not a Poshmark listing address: {url!r}")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{m['id']}-poshmark-{stamp}-text{'-dry' if dry else ''}.png"
        out: dict = {"ok": False, "saved": False, "shot": str(self.shot)}
        title, text = payload.get("title"), payload.get("description")
        page = await ctx.new_page()
        try:
            resp = await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            if resp is not None and resp.status == 404:
                return {**out, "error": "the edit page is gone (404)"}
            box, area = SEL["title"](page).first, SEL["description"](page).first
            try:
                await box.wait_for(state="visible", timeout=UPDATE_TIMEOUT_MS)
            except PlaywrightTimeout:
                await keep_evidence(page, self.shot, {"url": url, "found": False})
                return {**out, "error": "no title field on the edit page"}
            before_t = (await box.input_value()).strip()
            before_d = (await area.input_value()).strip() if await area.count() else ""
            out.update(title_before=before_t)
            want_t, want_d = payload.get("expect_title"), payload.get("expect_description")
            if (want_t and before_t != want_t.strip()) or (want_d and _squash(before_d) != _squash(want_d)):
                await keep_evidence(page, self.shot, {"url": url, "title_before": before_t, "expected": want_t})
                return {**out, "mismatch": before_t}
            if title is not None:
                await box.fill(title)
            if text is not None:
                await area.fill(text)
            await settle(page)
            after_t = (await box.input_value()).strip()
            after_d = (await area.input_value()).strip() if await area.count() else ""
            out.update(title_typed=after_t)
            await keep_evidence(page, self.shot, {"url": url, "title_before": before_t, "title_typed": after_t,
                                                  "dry": dry})
            if title is not None and after_t != title.strip():
                return {**out, "error": f"the title reads {after_t!r} after typing it: nothing saved"}
            if text is not None and _squash(after_d) != _squash(text):
                return {**out, "error": "the description reads otherwise after typing it: nothing saved"}
            if dry:
                return {**out, "ok": True}
            if go is not None and not go():
                return {**out, "error": "stopped before Save"}
            await SEL["update_listing"](page).first.click()
            out["saved"] = True
            out["save"] = await self._save_edit(page, m["id"])
            end = time.monotonic() + PUBLIC_CHECK_S * 3
            live = None
            while True:
                live = await asyncio.to_thread(PUBLIC_TEXT, url)
                shown = (live or {}).get("title")
                if title is None or (shown and shown.strip() == title.strip()) or time.monotonic() >= end:
                    break
                await asyncio.sleep(PUBLIC_EVERY_S)
            out["live_title"] = (live or {}).get("title")
            await keep_evidence(page, self.shot.with_name(self.shot.stem + "-after.png"),
                                {"url": url, "save": out["save"], "public_title": out["live_title"]})
            return {**out, "ok": title is None or (out["live_title"] or "").strip() == title.strip()}
        finally:
            await page.close()

    async def _save_edit(self, page: Page, listing_id: str) -> str:
        """After Update on the edit page (WO40): the Share Listing panel's List This Item for THIS edit (flow "edit",
        this listing's id) pressed once — that is what saves; then the page leaving the edit page. A page that left by
        itself (no panel) is taken as saved; the public listing decides either way. Returns what happened."""
        button = SEL["edit_save"](page, listing_id).first
        end = asyncio.get_running_loop().time() + UPDATE_TIMEOUT_MS / 1000
        while True:
            if "/edit-listing/" not in page.url:
                return "left the edit page"
            if await button.count() and await button.is_visible():
                break
            if asyncio.get_running_loop().time() > end:
                return "no Share Listing panel for this edit"
            await page.wait_for_timeout(POLL_MS)
        await button.click()                            # once — never pressed again
        try:
            await page.wait_for_url(lambda u: "/edit-listing/" not in u, timeout=UPDATE_TIMEOUT_MS)
            await page.wait_for_load_state("domcontentloaded")
            return "List This Item pressed"
        except PlaywrightTimeout:
            return "List This Item pressed, the page stayed"

    async def set_cover(self, ctx: BrowserContext, url: str, cover: Path, swap: tuple[int, Path] | None,
                        dry: bool = False, shots: Path | None = None) -> dict:
        """WO37 (the owner: "put the right photo first and change nothing else"). Poshmark's edit page has no photo
        order to change (its cover dialog only replaces): the cover is replaced by `cover` (the right photo's 3:4
        cover) and — `swap` (tile, file) — the tile where that photo was gets the old cover's own photo, so the
        listing keeps the same photos. The tiles are checked (exactly those two changed) before Update, which is
        pressed once — never in a dry run; then the public listing's cover must have changed. {"ok", "saved", "error",
        "shot"}."""
        m = SEL["listing_url"].search(urlparse(url or "").path)
        if m is None:
            return {"ok": False, "saved": False, "error": f"not a Poshmark listing address: {url!r}"}
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        self.shot = (shots or Path(".")) / f"{m['id']}-poshmark-{stamp}-cover.png"
        was = await asyncio.to_thread(PUBLIC_COVER, url)
        page = await ctx.new_page()
        try:
            await page.goto(SEL["edit_url"].format(base=self.base_url, id=m["id"]))
            await page.wait_for_load_state("domcontentloaded")
            tiles = SEL["edit_tiles"](page)
            await tiles.first.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)

            async def photos() -> list[str]:
                return [await SEL["edit_tile_photo"](tiles.nth(i)).first.get_attribute("src") or ""
                        for i in range(await tiles.count())]
            before = await photos()
            if swap is not None and not 0 < swap[0] < len(before):
                return {"ok": False, "saved": False, "error": f"no photo {swap[0] + 1} on the edit page ({len(before)})"}
            try:
                await self._replace(page, tiles.nth(0), cover)
                if swap is not None:
                    await self._replace(page, tiles.nth(swap[0]), swap[1])
            except (PosterError, PlaywrightTimeout) as e:     # left without Update: nothing saved
                await keep_evidence(page, self.shot, {"url": url, "before": before, "error": str(e)[:300]})
                return {"ok": False, "saved": False, "shot": str(self.shot), "error": str(e).splitlines()[0][:300]}
            after = await photos()
            changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
            want = [0] + ([swap[0]] if swap is not None else [])
            await keep_evidence(page, self.shot, {"url": url, "before": before, "after": after, "dry": dry})
            if len(after) != len(before) or changed != want:
                return {"ok": False, "saved": False, "shot": str(self.shot),
                        "error": f"the photos changed on the edit page aren't the ones replaced ({changed} vs {want}): "
                                 "nothing saved"}
            if dry:
                return {"ok": True, "saved": False, "shot": str(self.shot)}
            # Recorded on the live edit page (2026-10-13): Update doesn't save — it slides up the Share Listing panel
            # (the new cover, Promote My Closet, List This Item), and the edit is saved only by List This Item. That
            # press needs the owner's go-ahead (not given in WO37): the page is left as it is — nothing saved.
            return {"ok": False, "saved": False, "shot": str(self.shot), "cover": was,
                    "error": "Poshmark saves a photo change only through Update → Share Listing → List This Item, "
                             "which needs the owner's go-ahead: replaced on the page, nothing saved"}
        finally:
            await page.close()

    async def _replace(self, page: Page, tile: Locator, photo: Path) -> None:
        """One tile's photo replaced (WO37): hovered, its Edit overlay, the dialog's Replace given the file, its crop
        editor waited for (the photo is 3:4: Poshmark's default crop takes it whole), Apply."""
        await tile.scroll_into_view_if_needed()
        await tile.hover()
        await SEL["edit_tile_open"](tile).first.click(timeout=MENU_TIMEOUT_MS)
        dialog = SEL["photo_dialog"](page).first
        await dialog.wait_for(state="visible", timeout=MENU_TIMEOUT_MS)
        await SEL["photo_dialog_file"](dialog).first.set_input_files(str(photo))
        crop, waited = SEL["photo_dialog_crop"](dialog), 0
        while not await crop.count() and waited < MENU_TIMEOUT_MS:
            await page.wait_for_timeout(POLL_MS)
            waited += POLL_MS
        if not await crop.count():
            raise PosterError("the photo dialog didn't take the file (its crop editor never showed): nothing saved")
        await settle(page, 0.5, 1.0)
        await SEL["photo_dialog_apply"](dialog).first.click()
        await dialog.wait_for(state="hidden", timeout=MENU_TIMEOUT_MS)
        await settle(page, 0.5, 1.0)

    async def _public_state(self, url: str, want: bool) -> bool | None:
        """The listing's public page (the WO30 backfill checker: inventory status "available" or not), read until it
        says `want` — Poshmark may take a few seconds — at most PUBLIC_CHECK_S."""
        end = time.monotonic() + PUBLIC_CHECK_S
        while True:
            state = await asyncio.to_thread(PUBLIC_STATE, url)
            if state is None or state == want or time.monotonic() >= end:
                return state
            await asyncio.sleep(PUBLIC_EVERY_S)

    async def verify_live(self, page: Page, url: str, r: Render) -> None:
        """The base check (title and price), plus whether the page carries the SKU (recorded: owner's view only?)."""
        await super().verify_live(page, url, r)
        record = {"url": url, "title": True, "price": True, "sku_on_page": r.sku in await page.content()}
        self._evidence("live", r.sku).with_suffix(".json").write_text(json.dumps(record, indent=1), encoding="utf-8")
