"""One call writes both marketplaces' copy from the same facts; code enforces the hard limits."""
from __future__ import annotations

import difflib
import json
import re

import yaml

from thrift_agent.brain import llm
from thrift_agent.brain.sizes import kids_clothing_size, size_label, title_size
from thrift_agent.config import style_dir
from thrift_agent.schema import CopyOut, Ev, Facts, VerifyOut

TITLE_MAX, DEPOP_MAX = 80, 1000
TEXT_FIELDS = ("poshmark_title", "poshmark_description", "depop_description")
# kids_gender is the model's best guess for Poshmark's size tab, not evidence: the copy never states it. The flaws and
# the condition evidence are what the photos show: the copy never describes them (the owner's condition rule, below).
VIEW_EXCLUDE = {"cover_photo", "cover_upright", "photo_order", "photo_roles", "questions", "kids_gender",
                "kids_gender_confidence", "category_confidence", "category_alternatives", "premium",
                "flaws", "condition_evidence", "condition_alternative", "hang_tag_photo", "unworn", "box_photo"}
TAG_LINE = re.compile(r"(?m)^[ \t]*(#\w+[ \t]*)+\r?$")   # a line that is nothing but hashtags
TRAILING_TAGS = re.compile(r"(\s*#\w+)+\s*$")           # hashtags tacked onto the end of the last sentence

# The owner's condition rule (WO16, after the first live listing). Wear and flaws are never put in words — not in the
# title, the descriptions or the tags: the photos show them (every flaw photo is in the listing, never the cover), and a
# used item says so in ONE neutral line. A used item is never called like new, excellent or flawless.
USED = ("like_new", "excellent", "good", "fair")
CONDITION_LINE = "Gently pre-loved, please see photos for condition."
CONDITION_LINES = {"NWT": "New with tags.", "NWOT": "New without tags.", **{c: CONDITION_LINE for c in USED}}
NEW_IN_BOX = "New in box."      # NWT shoes whose box is in the seller's photos (WO18)
HAS_CONDITION_LINE = re.compile(r"gently\s+pre-?loved,?\s+please\s+see\s+(?:the\s+)?photos\s+for\s+(?:the\s+)?"
                                r"condition", re.I)
# Whole words and their inflections. "wear" alone is fine ("everyday wear"), wear with a measure of it is not ("light
# wear", "signs of wear", "wear and tear"); "worn" never is, even "never worn" (say "new without tags"). Left out on
# purpose, for what they also mean: faded (a wash), spots (a print), marks (a brand), wrinkle-free, stretch.
_WEAR_MEASURE = (r"(?:signs?\s+of|light|lightly|minor|minimal|some|slight|slightly|small|visible|general|normal|heavy|"
                 r"heavily|moderate|gentle|noticeable|little|faint)")
NEGATIVE_WORDS = re.compile(
    r"\b(dirt|dirty|grime|grimy|stain(?:s|ed|ing)?|scuff(?:s|ed|ing)?|worn|"
    rf"(?:{_WEAR_MEASURE}\s+)?wear[\s-]+and[\s-]+tear|{_WEAR_MEASURE}\s+wear(?:ing)?|"
    r"fray(?:s|ed|ing)?|pill(?:s|ed|ing)?|bobbl(?:e|es|ed|ing)|holes?|tears?|torn|tearing|rips?|ripped|ripping|"
    r"snag(?:s|ged|ging)?|smell(?:s|y|ed|ing)?|odou?rs?|musty|scratch(?:es|ed|ing)?|crack(?:s|ed|ing)?|"
    r"peel(?:s|ed|ing)|creas(?:e|es|ed|ing)|discolou?r(?:ed|ation|ing)?|yellow(?:ed|ing)|damage[ds]?|"
    r"defects?|defective|flaws?|flawed|imperfections?|blemish(?:es|ed)?|wrinkled|missing|loose\s+threads?|"
    r"stretched\s+out|(?:small|minor|light|faint|some|few|visible)\s+marks?|markings?)\b", re.I)
# Claims a used item never makes (the facts' grade says what Poshmark's condition field shows; the copy doesn't grade).
USED_CLAIMS = re.compile(r"\b(like[\s-]+new|excellent|mint\s+condition|pristine|perfect\s+condition|flawless|"
                         r"no\s+flaws|without\s+flaws|no\s+(?:signs\s+of\s+)?wear|as\s+new|new\s+condition)\b", re.I)
_SENTENCES = re.compile(r"(?<=[.!?])\s+")
# Cutoff shorts and jeans (WO27; live: a pair of cutoffs' "Frayed Hem" refused): their frayed or raw hem is the style,
# not wear — allowed there, and only there.
STYLE_HEMS = re.compile(r"\b(?:frayed|raw|fraying|distressed)[\s-]+(?:hems?|edges?|cuffs?)\b", re.I)
_CUTOFF = re.compile(r"\bcut[\s-]?offs?\b", re.I)


def cutoff(facts: Facts) -> bool:
    """Cutoff shorts or jeans: a "cutoff" item type, or denim / jean shorts and jeans."""
    text = f"{facts.item_type} {' '.join(facts.features)}"
    return bool(_CUTOFF.search(text)) or (facts.category in ("Shorts", "Jeans")
                                          and bool(re.search(r"\b(?:jeans?|denim)\b", text, re.I)))


def style_examples() -> str:
    path = style_dir()
    parts = []
    for f in sorted(path.glob("*.yaml")):
        parts.append(f"# {f.name}\n{f.read_text(encoding='utf-8')}")
    for f in sorted(path.glob("*.json")):
        parts.append(f"# {f.name}\n{f.read_text(encoding='utf-8')[:12000]}")
    return "\n\n".join(parts)


SYSTEM = """You write resale listings for one seller's closet, in her established style.

BRAND
- brand: the facts' brand by its full name as shops list it — "Alo Yoga" for a label that reads "alo", "Mango" for
  "MNG", "The North Face" for "TNF"; the name as written when it already is the full name. The same brand, never
  another one, never one guessed from the style; empty when the facts have no brand. The title and the description use
  this name, so buyers searching for it find the item.
- brand_label: exactly what the label says ("alo", "MNG"); empty when the facts have no brand.

POSHMARK
- Title — a shop window downtown: people walking past read the label. Short, natural and nice to read: 50–70
  characters, never over 80. The Brand FIRST, always, written as a shop sign writes it, never the label's
  all-caps logo ("BCBG Max Azria", not "BCBGMAXAZRIA"; "Farm Rio", not "FARM Rio"); real acronyms stay (UGG,
  H&M, DKNY). Then what it is, the one feature that sells it, colour, then "size X" (US size); each word starts
  with a capital letter. Include the style name when known — buyers search for it (e.g. "Birkenstock Arizona ...").
  NWT: the title ends with ", New with Tags"; NWOT: "New" right after the brand; a used item never says "New".
  Never in a title: style or model numbers and codes (letters mixed with digits, "RN 54867", "SKU …"), item ids,
  emoji, slashes ("Black & Green", not "Black/Green"), "&amp;"-style artefacts, stacked adjectives, a repeated word,
  "size size", condition words other than "New" (no NWT, EUC, "like new").
  Good titles from this closet: "Farm Rio Zodiac Print Maxi Dress Black Red Balloon Sleeve size M" · "Mango Satin
  Button-Down Blouse Camel Brown Patch Pocket size 4" · "UGG Suede Platform Slippers Tan & Sage Green size 7" ·
  "BCBG Max Azria Black Slouchy Shoulder Bag, New with Tags".
  Two garments sold together (a top with a skirt, shorts or pants; set_pieces in the facts) are a "2-Piece Set" in
  the title ("... Corset Top & Bubble Skirt 2-Piece Set size M"; 3 pieces: "3-Piece Set").
  No brand in the facts (unreadable, or the owner says the item has none): the title starts with the item, and no
  brand or designer name appears anywhere — never one guessed from the style.
  Decimal sizes use a dot (7.5), never a comma.
- short_name: the item's name for the owner's chat — brand + item, at most 6 words, no size,
  no colour ("MNG Knit Cardigan & Pants Set", "Tory Burch Ballet Flats").
- Sizes in the TITLE are US only, never EU: adults end with title_size ("size 7.5"); kids shoes use title_size
  verbatim ("Toddler size 7.5" / "Little Kid size 13" / "Big Kid size 4"), never a bare "size 7.5" and never
  "EU 24" in the title. The kids groups are Poshmark's (Toddler up to 12C, Little Kid 12.5-13.5C and 1-3Y, Big Kid
  3.5Y and up), not a brand's size chart: never another group word anywhere in the title. The EU size and the full
  label size_label ("EU 24 / US Toddler 7.5") go in the description's fit line only.
- Description, in this closet's proven shape:
  1) 2–4 short sentences describing what the photos show (type, color, material if known, details).
     Plain and specific; at most one adjective like "chic" or "versatile" — never a string of them.
  2) Then the condition: condition_line from the facts, verbatim, as its own line ("New with tags." / "New in box." /
     "New without tags." / for every used item "Gently pre-loved, please see photos for condition."). A fit line may go before it
     ("Size 38 EU, fits US 7.5-8.").
  3) If retail_price is known, the description ends with "Original retail $<price>." as its own last line
     (after the condition line).
  4) Then the footer if one is given. No keyword stuffing, no emojis.
- Style tags: none — leave poshmark_style_tags empty (the owner, 2026-10-12).

DEPOP
- Casual, first-person-seller voice, lowercase is fine. Same facts, fewer words; condition_line verbatim.
- ≤1000 characters INCLUDING a final line of exactly 5 hashtags. Then the footer.

HARD RULES
- Use ONLY the facts given. If a field is null, don't mention it. No guessed fabric, fit,
  measurements, era, "authentic", "smoke-free", or "true to size". A material word (leather, suede, silk...)
  only when `material` states it — an item_type or feature wording is not evidence.
- Color words must match the facts' colors; department words must match the department
  (never "kids" or "men's" for a Women's item) — past listings lost buyers over exactly this.
- Condition is never put in words beyond condition_line: no wear or flaw words anywhere — title, descriptions,
  style tags, hashtags (dirt, dirty, stain, scuff, worn — even "never worn" —, wear and tear, light wear, fraying,
  pilling, hole, tear, rip, snag, smell, odor, crease, crack, peeling, discoloration, damage, flaw, imperfection).
  The photos show the condition. A used item is never "like new", "excellent", "perfect", "pristine", "flawless" or
  "no flaws".
- Never copy wording from the examples — match their shape, not their text (older examples describe wear in words:
  never do that)."""


def facts_view(facts: Facts) -> dict:
    """The facts as the copywriter sees them. Null facts are omitted (invariant 1): an Ev with no value, a None
    scalar or an empty list is simply absent, so there is nothing null for the model to restate. The flaws and the
    condition evidence are left out (the photos show them); condition_line is the one thing to say about condition."""
    view: dict = {}
    for name, val in facts.model_dump(exclude=VIEW_EXCLUDE).items():
        if isinstance(getattr(facts, name), Ev):
            if val["value"] is None:
                continue
        elif val is None or val == []:
            continue
        view[name] = val
    if (label := size_label(facts)) is not None:      # "EU 24 / US Toddler 7.5" for a kids shoe, size_us otherwise
        view["size_label"] = label
    if (ts := title_size(facts)) is not None:          # "Toddler size 7.5" / "size 7.5": the only size the title shows
        view["title_size"] = ts
    view["condition_line"] = condition_line(facts)
    return view


def condition_line(facts: Facts) -> str:
    """The one thing the copy says about condition: "New with tags." ("New in box." for shoes whose box is in the
    photos), "New without tags.", or for any used item the neutral pre-loved line."""
    if facts.condition == "NWT" and facts.box_photo is not None:
        return NEW_IN_BOX
    return CONDITION_LINES[facts.condition]


def write(facts: Facts, model: str, cfg: dict) -> CopyOut:
    view = facts_view(facts)
    content = [llm.text(
        "STYLE EXAMPLES\n" + style_examples() +
        "\n\nFACTS\n" + json.dumps(view, indent=1) +
        f"\n\nPOSHMARK FOOTER: {cfg['poshmark_footer']}\nDEPOP FOOTER: {cfg['depop_footer']}"
    )]
    out = llm.ask(model, SYSTEM, content, CopyOut, "write_listing", "Write both listings", max_tokens=2500)
    return clean(out)


def fix_decimal_commas(s: str) -> str:
    return re.sub(r"(?<=\d),(?=5\b)", ".", s)


_ESCAPED_BREAK = re.compile(r"\\r\\n|\\n|\\r")


def unescape_breaks(text: str) -> str:
    """A line break the model wrote as the two characters backslash + n is a line break (WO24, live: the verifier's
    rewrite left "…a bubble hem.\\nGently pre-loved…" in two listings); a written tab is a space."""
    return _ESCAPED_BREAK.sub("\n", text or "").replace("\\t", " ")


def _cut_at_word(text: str, limit: int) -> str:
    """At most `limit` chars, backed up to the last space when there is one."""
    head = text[:limit + 1]
    return head.rsplit(" ", 1)[0] if " " in head else text[:limit]


def clamp_title(title: str) -> str:
    title = re.sub(r"^\s*copy\s*[-–:]\s*", "", title, flags=re.I)
    title = re.sub(r"\s+", " ", fix_decimal_commas(title)).strip()
    if len(title) <= TITLE_MAX:
        return title
    return _cut_at_word(title, TITLE_MAX).rstrip(" -,|")



_PIECES = re.compile(r"\b(?:\d|two|three|four)[-\s]?piece\b", re.I)
_SIZE_TAIL = re.compile(r"\s+(?:(?:Toddler|Little Kid|Big Kid)\s+)?size\s+\S+\s*$", re.I)


def ensure_set_title(title: str, facts: Facts) -> str:
    """A set (facts.set_pieces, WO25) says "<n>-Piece Set" in its title: "… Bubble Skirt Set size M" becomes "… Bubble
    Skirt 2-Piece Set size M", a title without "Set" gets the phrase before its size. Left as it is when it already says
    so, for one garment, or when the 80 characters have no room."""
    n = facts.set_pieces
    if not n or _PIECES.search(title):
        return title
    phrase = f"{n}-Piece Set"
    if re.search(r"\bset\b", title, re.I):
        new = re.sub(r"\bset\b", phrase, title, count=1, flags=re.I)
    elif m := _SIZE_TAIL.search(title):
        new = f"{title[:m.start()]} {phrase}{title[m.start():]}"
    else:
        new = f"{title} {phrase}"
    return new if len(new) <= TITLE_MAX else title

_NEW_WORD = re.compile(r"^(?:new|nwt|nwot)$", re.I)


def _brand_span(words: list[str], brand: str) -> tuple[int, int] | None:
    """Where the brand's words sit in the title's words ("J.Crew" matches "J. Crew"): (start, end), else None."""
    want = re.sub(r"[^a-z0-9]", "", brand.lower())
    n = len(brand.split())
    for size in (n, n + 1, n - 1, 1, 2, 3):
        for i in range(0, max(0, len(words) - size + 1)):
            if size > 0 and re.sub(r"[^a-z0-9]", "", "".join(words[i:i + size]).lower()) == want:
                return i, i + size
    return None


def title_order(title: str, facts: Facts) -> str:
    """The brand FIRST (WO27; e.g. "100% Merino New J.Crew Wide Leg Sweater Pants Blue size M"): moved to the front
    from wherever the copy put it, spelled as the facts spell it, added when missing. "New" / "NWT" / "NWOT" — only for
    NWT and NWOT — right after the brand, never before it; a used item never says it. The rest keeps its order."""
    title = re.sub(r",?\s*\bNew\s+with(?:out)?\s+Tags\b", " New", title, flags=re.I)   # WO50's ending: one "New" here
    words = re.sub(r"\bbrand\s+new\b", "New", title, flags=re.I).split()     # "Brand New" is one "New"
    brand = (facts.brand.value or "").strip()
    span = _brand_span(words, brand) if brand else None
    rest = words[:span[0]] + words[span[1]:] if span else words
    new = any(_NEW_WORD.match(w) for w in rest)
    rest = [w for w in rest if not _NEW_WORD.match(w)]
    head = [*(brand.split() if brand else []), *(["New"] if new and facts.condition in ("NWT", "NWOT") else [])]
    return " ".join([*head, *rest])


def strip_tag_lines(body: str) -> str:
    """Remove hashtag-only lines anywhere in the body (plus a run of hashtags at its very end), then tidy the gaps.

    Anywhere, not just the tail: after the verifier appends a sentence below the model's tag line, a trailing-only
    strip would leave those hashtags in the body and clean() would add a second tag line."""
    body = TAG_LINE.sub("", body)
    body = TRAILING_TAGS.sub("", body)
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def changed_fields(draft: CopyOut, audit: VerifyOut) -> list[str]:
    """Names of the copy fields the verifier REWROTE: words added or changed, compared word by word — case,
    punctuation, emoji, hashtags and line breaks aside; the Depop body without its hashtag line, which the verifier
    never sees (verify() strips it). Words only taken out are no rewrite: stripping is the verifier's job, and its
    removals live (WO27: a wear phrase or an emoji it took out without listing it made a listing a draft, six times)."""

    def words(name: str, text: str) -> list[str]:
        text = unescape_breaks(text)                        # a break written as "\\n" is no rewrite
        if name == "depop_description":
            text = strip_tag_lines(text)
        return re.findall(r"[^\W_]+", re.sub(r"#\w+", " ", text).casefold())

    def rewrote(a: list[str], b: list[str]) -> bool:
        ops = difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
        return any(tag in ("insert", "replace") for tag, *_ in ops)

    return [name for name in TEXT_FIELDS
            if rewrote(words(name, getattr(draft, name)), words(name, getattr(audit, name)))]


# "… per the seller's note", "according to the seller", "the seller notes that …" — a listing states its facts plainly
# (the owner, 2026-11-30: live, an import's text read "… protective coating per the seller's note.").
_SOURCE = r"(?:the\s+)?(?:seller|owner|original\s+listing|seller['’]s\s+(?:note|notes|description|listing))"
_ATTRIBUTION = re.compile(
    r"\s*[,(—–]?\s*\b(?:as\s+)?(?:per|according\s+to|as\s+(?:noted|stated|described|mentioned|listed)\s+by)\s+"
    r"(?:the\s+)?(?:seller|owner|original\s+listing)(?:['’]s)?(?:\s+(?:note|notes|description|listing|words))?\b\)?"
    r"(?:\s*,)?", re.IGNORECASE)
_ATTRIBUTION_LEAD = re.compile(rf"\b{_SOURCE}\s+(?:notes|says|mentions|states|reports|confirms|describes)\s+"
                               r"(?:that\s+)?", re.IGNORECASE)


def no_attribution(text: str | None) -> str:
    """The text with every "per the seller's note" / "according to the seller" / "the seller notes that" taken out —
    the fact stays, stated plainly ("… coating per the seller's note." → "… coating."; "The seller notes that it was
    worn twice." → "It was worn twice.")."""
    if not text:
        return text or ""
    out, n1 = _ATTRIBUTION.subn("", text)
    out, n2 = _ATTRIBUTION_LEAD.subn("", out)
    if not (n1 or n2):
        return text
    out = re.sub(r"[ \t]+([.,;:!?])", r"\1", out)
    out = re.sub(r",\s*([.;:!?])", r"\1", out)
    out = re.sub(r"[ \t]{2,}", " ", out).strip()
    return re.sub(r"(^|[.!?]\s+|\n[ \t]*)([a-z])", lambda m: m[1] + m[2].upper(), out)   # a sentence now starting low


def clean(out: CopyOut) -> CopyOut:
    out.poshmark_title = clamp_title(unescape_breaks(out.poshmark_title))
    out.poshmark_description = no_attribution(fix_decimal_commas(unescape_breaks(out.poshmark_description))).strip()
    out.poshmark_style_tags = []                           # no style tags on Poshmark (the owner, 2026-10-12)
    out.brand = re.sub(r"\s+", " ", out.brand or "").strip()
    out.brand_label = re.sub(r"\s+", " ", out.brand_label or "").strip()
    tags = [re.sub(r"[^\w]", "", t.lower()) for t in out.depop_hashtags]
    out.depop_hashtags = [t for t in tags if t][:5]
    body = no_attribution(strip_tag_lines(fix_decimal_commas(unescape_breaks(out.depop_description))))   # its tags
    tag_line = " ".join(f"#{t}" for t in out.depop_hashtags)
    limit = DEPOP_MAX - len(tag_line) - 2                    # body + blank line + tag line <= DEPOP_MAX
    if len(body) > limit:
        body = _cut_at_word(body, limit - 1).rstrip() + "\u2026"   # one char reserved for the ellipsis
    out.depop_description = f"{body}\n\n{tag_line}" if tag_line else body
    return out


def ensure_retail_line(description: str, facts: Facts) -> str:
    """The Poshmark description ends with "Original retail $<price>." (WO26; was "Retail $…") when the facts know the
    retail price — a retailer screenshot, a seller note, a hang tag in the photos — and the copy doesn't already say it
    ("Retail $128", "Retails for $128" anywhere in the text is left alone)."""
    m = re.search(r"\d+(?:\.\d+)?", (facts.retail_price.value or "").replace(",", ""))
    text = description.rstrip()
    if not m or re.search(r"\bretail\w*[^\n$]{0,10}\$", text, re.I):
        return description
    return f"{text}\nOriginal retail ${int(float(m.group()))}."


def piece_size_line(facts: Facts) -> str | None:
    """A set whose pieces have different sizes says which piece is which (WO33, the owner's rule): "Cardigan: size S.
    Pants: size XS." None for one size."""
    pieces = [p for p in facts.piece_sizes if p.piece.strip() and p.size.strip()]
    if len(pieces) < 2 or len({p.size.strip().upper() for p in pieces}) < 2:
        return None
    return " ".join(f"{p.piece.strip()[:1].upper()}{p.piece.strip()[1:]}: size {p.size.strip()}." for p in pieces)


_PIECE_LINE = re.compile(r"^\s*[\w' -]{2,30}:\s*size\s+\S+\.(?:\s+[\w' -]{2,30}:\s*size\s+\S+\.)+\s*$", re.I)


def ensure_piece_sizes(description: str, facts: Facts) -> str:
    """The pieces' sizes in a line of their own, right before the condition line (else at the end) — where the
    premium feature lines go too; an older such line is replaced, never doubled. Run it twice, same text."""
    line = piece_size_line(facts)
    rows = description.rstrip().split("\n")
    kept = [r for r in rows if not _PIECE_LINE.match(r)]
    if line is None:
        return "\n".join(kept) if len(kept) != len(rows) else description
    at = next((i for i, r in enumerate(kept) if HAS_CONDITION_LINE.search(r) or _NEW_LINE.match(r)), len(kept))
    return "\n".join(kept[:at] + [line] + kept[at:])


_NEW_LINE = re.compile(r"^\s*new (?:with|without) tags\.|^\s*new in box\.", re.I)


_TITLE_SIZE = re.compile(r"\b(?:(?:Toddler|Little Kid|Big Kid)\s+)?size\s+[A-Za-z0-9./-]+", re.I)


def ensure_title_size(title: str, facts: Facts) -> str:
    """The title's size is the listing's (WO33): a "size …" that says another size becomes this one; a title without
    one gets it at the end ("… 2-Piece Set size S"). Nothing without a US size."""
    phrase = title_size(facts)
    found = list(_TITLE_SIZE.finditer(title))
    if not phrase:                                      # WO37 (live: the Clarks' "size 8", read from no photo)
        return re.sub(r"\s{2,}", " ", _TITLE_SIZE.sub("", title)).strip(" ,-") if found else title
    if found:
        last = found[-1]
        if last.group(0).lower() == phrase.lower():
            return title
        return f"{title[:last.start()]}{phrase}{title[last.end():]}".strip()
    return f"{title.rstrip()} {phrase}"


SHORT_WORDS, SHORT_CHARS = 6, 40


def short_name(proposed: str | None, title: str, facts: Facts | None = None) -> str:
    """The item's short name for the group's "✅ <short name> · $X" (WO34, the owner: brand + item, about 6 words at
    most, no size, no colour): the copy step's own, when it is that; else the title, its size phrase and colours taken
    out, cut at a word near 40 characters (the items from before WO34 have only a title)."""
    colors = {c.lower() for c in (facts.colors if facts else [])} | {w.lower() for w in
                                                                     ((facts.color_name or "").split() if facts else [])}

    def clean(text: str) -> str:
        text = re.sub(r"\b(?:(?:Toddler|Little Kid|Big Kid)\s+)?size\s+\S+", "", text or "", flags=re.I)
        words = [w for w in text.split() if w.lower().strip(",.") not in colors]
        return re.sub(r"\s{2,}", " ", " ".join(words)).strip(" ,-·")

    mine = clean(proposed or "")
    if mine and len(mine.split()) <= SHORT_WORDS and len(mine) <= SHORT_CHARS + 15:
        return mine
    text = clean(title)
    if len(text) <= SHORT_CHARS:
        return text
    cut = text[:SHORT_CHARS + 1].rsplit(" ", 1)[0]
    return re.sub(r"\s*(?:&|and|with|in|of|-)$", "", cut, flags=re.I).strip(" ,-·") or text[:SHORT_CHARS]


def fix_title(title: str, facts: Facts) -> str:
    """What the copy check flags in a title, fixed in place (WO33, the owner: the copy check fixes, never holds):
    "New" in a used item's title (the brand's own word aside — New Balance) and an EU size ("EU 38", "(EU 38)"): the
    title is US-only. Run it twice, same title."""
    if facts.condition not in ("NWT", "NWOT"):
        brand = (facts.brand.value or "").strip()
        parts = re.split(f"({re.escape(brand)})", title, flags=re.I) if brand else [title]
        title = "".join(p if brand and p.lower() == brand.lower() else
                        re.sub(r"(?<!like )\bnew\b\s*", "", p, flags=re.I) for p in parts)
    title = re.sub(r"\s*\(?\bEU\s*\d{2}(?:[.,]\d)?\)?", "", title, flags=re.I)
    return re.sub(r"\s{2,}", " ", title).strip()


def ensure_label_size(description: str, facts: Facts) -> str:
    """A kids size settled from the label's height or age (WO23): the label as printed goes in the description too,
    "Label size: 4 ans / 104 cm." — the buyer sees the US size on the listing and what the garment itself says.
    Nothing when the description already quotes the label, or the size didn't come from the table."""
    printed = (facts.size_printed.value or "").strip()
    from thrift_agent.post.fallback import dual_parts
    if not printed or printed.lower() in description.lower():
        return description
    if (parts := dual_parts(printed)) is not None:          # WO50: "Size S/M (fits S–M)."
        line = f"Size {printed} (fits {parts[0]}–{parts[1]})."
        return description if line.lower() in description.lower() else f"{description.rstrip()}\n{line}"
    if facts.department != "Kids" or facts.category.strip().lower() == "shoes" or kids_clothing_size(printed) is None:
        return description
    return f"{description.rstrip()}\nLabel size: {printed}."


def condition_wording(text: str, condition: str, style_ok: bool = False) -> str:
    """`text` under the owner's condition rule: every sentence that puts wear or a flaw in words (NEGATIVE_WORDS), or
    grades a used item (USED_CLAIMS), is dropped — the photos show the condition — and a used item's text carries
    CONDITION_LINE: where the first dropped sentence was, else as its own line before a closing "Retail $…" line,
    else at the end. Nothing else changes: a dropped sentence is never rewritten, only left out. `style_ok`: a cutoff's
    "frayed hem" / "raw hem" is its style, not wear (WO27)."""
    used, mark, marked = condition in USED, "\x00", False
    lines = []
    for line in text.split("\n"):
        kept = []
        for sentence in _SENTENCES.split(line.strip()) if line.strip() else []:
            probe = STYLE_HEMS.sub(" ", sentence) if style_ok else sentence
            if NEGATIVE_WORDS.search(probe) or (used and USED_CLAIMS.search(sentence)):
                if not marked:
                    kept.append(mark)
                    marked = True
            else:
                kept.append(sentence)
        lines.append(" ".join(kept))
    body = "\n".join(lines)
    if used and not HAS_CONDITION_LINE.search(body):
        if marked:
            body = body.replace(mark, CONDITION_LINE)
        else:
            rows = body.rstrip().split("\n")
            at = (len(rows) - 1 if re.match(r"\s*(?:original\s+)?retail\b", rows[-1], re.I) and len(rows) > 1
                  else len(rows))
            body = "\n".join(rows[:at] + [CONDITION_LINE] + rows[at:])
    body = re.sub(r"[ \t]+\n", "\n", body.replace(mark, "")).replace(" \n", "\n")
    return re.sub(r"\n{3,}", "\n\n", body).strip()


def condition_rule(out: CopyOut, facts: Facts) -> CopyOut:
    """The owner's condition rule on finished copy (after the verifier): both descriptions through
    condition_wording(), and no style tag or hashtag that names wear. The title is left as it is: a title that breaks
    the rule is a lint problem, not something to cut."""
    style_ok = cutoff(facts)
    out.poshmark_description = condition_wording(out.poshmark_description, facts.condition, style_ok)
    out.depop_description = condition_wording(strip_tag_lines(out.depop_description), facts.condition, style_ok)
    out.poshmark_style_tags = [t for t in out.poshmark_style_tags if not NEGATIVE_WORDS.search(t)]
    out.depop_hashtags = [t for t in out.depop_hashtags if not NEGATIVE_WORDS.search(t)]
    return clean(out)                                  # re-attaches the hashtag line within Depop's limit


def dump(out: CopyOut) -> dict:
    return yaml.safe_load(out.model_dump_json())
