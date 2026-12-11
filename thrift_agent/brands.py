"""Brand names as each site's brand list has them (WO27, WO34; WO36 — the owner's rules of 2026-10-11 and 2026-10-12).

The names tried, in order (candidates()): the brand as shops list it (the copy step's `brand`: "Alo Yoga" for an "alo"
label, "Mango" for "MNG"), the label's own text (`brand_label`), the alias file's name for either (alo → Alo Yoga,
MNG → Mango, …), then the two parts of a name like "MNG (Mango)".

On each site (choose()):
1. a name of ours EXACTLY — case, spaces, punctuation, "&" vs "and" and accents aside (key());
2. else the site's own suggestion that is a whole name of ours followed by more words ("alo" → "Alo Yoga"; whole
   words: "Alo" is never "ALOHAS") — taken only when exactly one option fits;
3. else none: Depop's "Other", no brand on Vinted and Poshmark — and the note lists what the site offered, so the alias
   can be added.
Never the other way round: a site's name that is only the START of ours ("Solid" for "Solid & Striped", "Seven" for
"Seven Wonders") is never taken, nor a similar one. What is typed into a site's search is a name of ours or another
spelling of it (spellings(): "J.Crew" → "J. Crew") — never a word of it.

The alias file maps a reading — a label's text, a short form, a spelling — to the name shops list:
data/brand_aliases.json (tracked: the curated start, alo → Alo Yoga, MNG → Mango, …) under the corrections learned on the
Mac (paths.brand_aliases, data/brand_aliases.learned.json, ignored by git — a tracked file written at runtime would block
the deploy's pull): the owner's card reply "brand Alo Yoga" (the label's text → her name), and a site's own spelling
of the same name ("J.Crew" → "J. Crew")."""
from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CURATED = ROOT / "data" / "brand_aliases.json"     # tracked: the well-known short forms (WO36)
# Resolved live (2026-10-04): Poshmark lists "J. Crew" and "J. Crew Factory", never "J.Crew".
SEED = {"J.Crew": "J. Crew"}


# A company suffix is one word however a site writes it: "Thursday Boot Co" = "Thursday Boot Company" (live
# 2026-10-20: Poshmark's Brand left empty and Depop's "Other" for a brand both list as "Thursday Boot Company").
SUFFIX = {"company": "co", "corporation": "corp", "incorporated": "inc", "limited": "ltd"}


def key(name: str | None) -> str:
    """Comparison form: case, spaces, punctuation and accents ignored, "&" = "and", "Company" = "Co"."""
    return "".join(words(name))


def words(name: str | None) -> list[str]:
    """A name's words as key() reads them ("Levi's" → levis, "H&M" → h and m, "Boot Company" → boot co)."""
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    return [SUFFIX.get(w, w) for w in re.findall(r"[a-z0-9]+", re.sub(r"['’`]", "", s.replace("&", " and ")))]


def exact(ours: str, options: list[str]) -> str | None:
    """The option that IS our brand (the same key), else None."""
    return next((o for o in dict.fromkeys(options) if o and key(o) and key(o) == key(ours)), None)


def extends(ours: str | None, option: str | None) -> bool:
    """`option` is the whole of `ours` followed by more words ("Alo" → "Alo Yoga") — whole words only ("Alo" never
    "ALOHAS"); never the other way round ("Solid & Striped" is not extended by "Solid")."""
    o, x = words(ours), words(option)
    return bool(o) and len(x) > len(o) and x[:len(o)] == o


def choose(names: list[str], options: list[str]) -> tuple[str | None, str | None, str | None]:
    """(the option to pick, how — "exact" | "extends", the name of ours it came from), or (None, None, None): a name
    of ours exactly, in order; else the ONE option that is a name of ours followed by more words."""
    opts = [o for o in dict.fromkeys(options) if o and key(o)]
    for n in names:
        if (o := exact(n, opts)) is not None:
            return o, "exact", n
    for n in names:
        longer = {key(o): o for o in opts if extends(n, o)}
        if len(longer) == 1:
            return next(iter(longer.values())), "extends", n
    return None, None, None


def offered(options: list[str], limit: int = 6) -> str:
    """" (it offers: A, B, …)" — the site's top suggestions, for the note that lets the alias be added."""
    shown = list(dict.fromkeys(o for o in options if o and key(o) != "other"))[:limit]
    return f" (it offers: {', '.join(shown)})" if shown else ""


def pick_any(names: list[str], options: list[str], site: str = "Poshmark") -> tuple[str | None, str | None]:
    """(the option to pick, the note to report) for our names (candidates()) among a site's options; (None, why — with
    what it offered) when none fits: Brand is then left empty (optional on Poshmark). A different spelling, or a
    longer name, is reported; the same name isn't."""
    choice, how, came = choose(names, options)
    if choice is None:
        return None, f"brand left empty: {site}'s list has no '{names[0] if names else ''}'{offered(options)}"
    first = names[0]
    if how == "exact" and choice.lower() == first.lower():
        return choice, None
    return choice, f"brand set to '{choice}' (from '{came if how == 'extends' else first}')"


def pick(ours: str, options: list[str]) -> tuple[str | None, str | None]:
    """pick_any for one name, on Poshmark's form."""
    return pick_any([ours], options)


def strict_pick(ours: str, options: list[str]) -> tuple[str | None, str | None]:
    """Depop, Vinted (WO30's Playwright posters): the same rules, their own note."""
    choice, how, came = choose([ours], options)
    if choice is None:
        return None, f"brand left empty (no '{ours}' in its brand list){offered(options)}"
    return choice, None if choice == ours else f"brand set to '{choice}' (from '{ours}')"


def spellings(name: str) -> list[str]:
    """What may be typed into a site's brand search for `name`: the name as written, then other spellings of the SAME
    name — "J.Crew" / "J. Crew", "&" / "and" — never another word of it (the owner, 2026-10-11: no first-word search)."""
    out = [name, re.sub(r"\.\s+", ".", name), re.sub(r"\.(?=[A-Za-z])", ". ", name),
           re.sub(r"\s*&\s*", " and ", name)]
    return list(dict.fromkeys(v.strip() for v in out if v and v.strip()))


def parts(name: str | None) -> list[str]:
    """The two parts of a two-part name ("MNG (Mango)" → MNG, Mango; split at brackets and slashes, never at "&": H&M);
    [] for a one-part name."""
    found = [p.strip(" -") for p in re.split(r"[()\[\]/]", name or "") if p.strip(" -")]
    return found if len(found) > 1 else []


def spelling_of(name: str | None, other: str | None) -> bool:
    """`other` is the name itself or one of its parts, spelled another way."""
    return bool(name and other) and key(other) in {key(n) for n in [name, *parts(name)]}


def candidates(brand: str | None, label: str | None = None, aliases: "Aliases | None" = None) -> list[str]:
    """The names to try on every site, in order (WO36): the brand as shops list it, the label's text, the alias file's
    name for each, then the two parts of a two-part name ("MNG (Mango)" → MNG, Mango) and their aliases. One entry per
    name (key())."""
    out: list[str] = []

    def add(n: str | None) -> None:
        n = (n or "").strip()
        if n and key(n) and key(n) not in {key(o) for o in out}:
            out.append(n)
    tops = [n for n in (brand, label) if n and n.strip()]
    for n in tops:
        add(n)
    for n in tops:
        add(aliases.alias(n) if aliases is not None else None)
    for n in tops:
        for p in parts(n):
            add(p)
            add(aliases.alias(p) if aliases is not None else None)
    for n in list(out):                     # WO52 §1: then the parent of a sub-line ("Zara TRF Collection" → "Zara")
        for p in parents(n):
            add(p)
            add(aliases.alias(p) if aliases is not None else None)
    return out


# ---------------------------------------------------------------- WO52 §1: parent brands, big brands

PARENTS = ROOT / "data" / "brand_parents.json"
BIG = ROOT / "data" / "big_brands.json"
_PARENTS: dict | None = None
_BIG: set[str] | None = None


def _parents_data() -> dict:
    global _PARENTS
    if _PARENTS is None:
        try:
            _PARENTS = json.loads(PARENTS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _PARENTS = {}
    return _PARENTS


def parents(name: str | None) -> list[str]:
    """The names a sub-line falls back to, nearest first: the table's parent ("Free People Movement" → Free People),
    else the name without its trailing sub-line words one at a time ("Zara TRF Collection" → "Zara TRF" → "Zara",
    "ASTR the Label" → "ASTR"; never the first word alone dropped). A name in `keep` stays itself."""
    d = _parents_data()
    n = (name or "").strip()
    if not n or key(n) in {key(k) for k in d.get("keep") or []}:
        return []
    out: list[str] = []
    explicit = {key(k): v for k, v in (d.get("explicit") or {}).items()}
    subs = sorted((s.lower() for s in d.get("sub_lines") or []), key=len, reverse=True)
    cur = n
    for _ in range(6):
        if key(cur) in explicit:
            nxt = explicit[key(cur)]
        else:
            nxt = None
            for s in subs:
                m = re.match(rf"^(.+?)[\s\-]+{re.escape(s)}$", cur, re.I)
                if m and m.group(1).strip():
                    nxt = m.group(1).strip(" -,")
                    break
        if not nxt or key(nxt) == key(cur) or key(nxt) in {key(o) for o in out}:
            break
        out.append(nxt)
        if key(nxt) in {key(k) for k in d.get("keep") or []}:
            break
        cur = nxt
    return out


def big(name: str | None, extra: list[str] | None = None) -> bool:
    """WO52 §1: a brand common in resale (data/big_brands.json, the price table's brands via `extra`) — or a sub-line
    of one — never ends a listing as "no brand"."""
    global _BIG
    if _BIG is None:
        try:
            _BIG = {key(b) for b in json.loads(BIG.read_text(encoding="utf-8")).get("brands") or []}
        except (OSError, ValueError):
            _BIG = set()
    keys = _BIG | {key(b) for b in extra or []}
    return any(key(n) in keys for n in [name, *parents(name)] if n)


# ---------------------------------------------------------------- WO51 §3: the trademark guard

TRADEMARKS = ROOT / "data" / "trademarks.json"
_MARKS: list[str] | None = None
_CHARACTERS: list[dict] | None = None


def marks() -> list[str]:
    """The guarded marks (data/trademarks.json), longest first (so "Polo Ralph Lauren" is found before "Ralph Lauren")."""
    global _MARKS
    if _MARKS is None:
        try:
            data = json.loads(TRADEMARKS.read_text(encoding="utf-8"))
            _MARKS = sorted({m for m in data.get("marks") or [] if m and m.strip()}, key=len, reverse=True)
        except (OSError, ValueError):
            _MARKS = []
    return _MARKS


def characters() -> list[dict]:
    """WO74 7c: the guarded character and film names that are also ordinary words or people's names (data/trademarks.json
    "characters": Belle, Jasmine, Aurora, Anna, Snow White…) — each group with its owner ("of": Disney), its names and
    films (longest first), its cue words, and the phrases where neither a name nor a cue counts ("not")."""
    global _CHARACTERS
    if _CHARACTERS is None:
        try:
            groups = json.loads(TRADEMARKS.read_text(encoding="utf-8")).get("characters") or []
        except (OSError, ValueError):
            groups = []
        clean = lambda xs: sorted({str(x) for x in xs or [] if x and str(x).strip()}, key=len, reverse=True)  # noqa: E731
        _CHARACTERS = [{"of": str(g.get("of") or ""), "names": clean(g.get("names")), "films": clean(g.get("films")),
                        "cues": clean(g.get("cues")), "not": clean(g.get("not"))} for g in groups if isinstance(g, dict)]
    return _CHARACTERS


def _mark_re(mark: str) -> re.Pattern:
    """A mark as a whole phrase, its spacing / dots / hyphens / apostrophes / "&" written any way ("Levi's" = "Levis",
    "Spider-Man" = "Spider Man", "Tiffany & Co" = "Tiffany and Co"), case and accents aside (the text is folded too)."""
    folded = unicodedata.normalize("NFKD", mark).encode("ascii", "ignore").decode().lower()
    out = []
    for ch in folded:
        if ch in " -.":
            out.append(r"[\s\-.]*")
        elif ch in "'’`":
            out.append(r"['’`]?")
        elif ch == "&":
            out.append(r"(?:&|and)")
        else:
            out.append(re.escape(ch))
    return re.compile(r"(?<![a-z0-9])" + "".join(out) + r"(?![a-z0-9])", re.I)


# WO74 7c: a hyphen and an apostrophe however typed (an en dash in "Belle-inspired", a curly "Belle's") - they folded
# to "?" before, and neither a "-inspired" after one nor a curly "Levi's" was found
SAME = {**dict.fromkeys(map(chr, (0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212)), "-"),
        **dict.fromkeys(map(chr, (0x2018, 0x2019, 0x02BC)), "'")}


def _fold(text: str) -> str:
    """Accents off, one character for one — positions in the folded text are the original's (é → e); every dash a
    hyphen, every apostrophe a straight one."""
    return "".join(SAME.get(c) or (unicodedata.normalize("NFKD", c).encode("ascii", "ignore").decode() or "?")[:1]
                   for c in text)


def own_mark(mark: str, own: list[str], ok_text: str = "") -> bool:
    """`mark` is the item's own: one of its names (the brand, the label's text, an alias) is it, contains it or is
    contained in it ("Ralph Lauren" in "Polo Ralph Lauren"), or the text that may name it (its style name, a collab
    its label shows) does."""
    m = key(mark)
    if not m:
        return True
    for n in own:
        k = key(n)
        if k and (k == m or m in k or k in m):
            return True
    return bool(ok_text) and bool(_mark_re(mark).search(_fold(ok_text)))


def _blank(folded: str, phrases: list[str]) -> str:
    """`folded` with every occurrence of these phrases turned to spaces — positions kept."""
    out = folded
    for phrase in phrases:
        for a, b in [m.span() for m in _mark_re(phrase).finditer(out)]:
            out = out[:a] + " " * (b - a) + out[b:]
    return out


def _cue_re(cue: str) -> re.Pattern:
    """A cue word as written — its hyphen kept ("dress-up": never the verb of "easy to dress up or down"), case aside."""
    words = [re.escape(w) for w in _fold(cue).lower().split()]
    return re.compile(r"(?<![a-z0-9])" + r"\s+".join(words) + r"(?![a-z0-9])", re.I)


def _spans(folded: str, names: list[str]) -> list[tuple[int, int, str]]:
    """Each name's whole-phrase occurrences, a longer name first ("The Little Mermaid" before "Little Mermaid")."""
    out: list[tuple[int, int, str]] = []
    for name in names:
        for m in _mark_re(name).finditer(folded):
            a, b = m.span()
            if not any(x <= a and b <= y for x, y, _ in out):
                out.append((a, b, name))
    return out


def _cues(folded: str, group: dict) -> list[tuple[int, int]]:
    out = [m.span() for cue in group["cues"] for m in _cue_re(cue).finditer(folded)]
    if group["of"]:
        out += [m.span() for m in _mark_re(group["of"]).finditer(folded)]
    return out


def character_hits(text: str | None, own: list[str] | None = None, context: str = "") -> list[tuple[int, int, str, str]]:
    """WO74 7c: the names of data/trademarks.json "characters" that ARE the character in `text` — (start, end, name,
    owner). A name counts with a cue in the same text outside its own words: a cue word, one of the films, the
    owner's mark ("Belle Princess Costume", "Princess Jasmine", "Belle-inspired princess costume dress", "Frozen
    Elsa"); a film with a cue word, a name, another film or the owner's mark; either with one in `context` (a
    hashtag's: the listing's title). Never inside a phrase of the group's "not" ("Anna Sui", "Aurora Borealis",
    "costume jewelry", "princess seams") nor of the item's own names (`own`: on her Princess Polly listing "Princess"
    is no cue). "Jasmine green tea scent", "Snow White sneakers", "Anna Sui dress": no cue, nothing."""
    out = []
    for g in characters():
        skip = [p for p in (*g["not"], *(own or [])) if p and str(p).strip()]
        t, c = _blank(_fold(text or ""), skip), _blank(_fold(context or ""), skip)
        names, films, cues = _spans(t, g["names"]), _spans(t, g["films"]), _cues(t, g)
        ctx_cues, ctx_names, ctx_films = bool(_cues(c, g)), bool(_spans(c, g["names"])), bool(_spans(c, g["films"]))

        def apart(a: int, b: int, spans) -> bool:          # one of `spans` outside the words a..b
            return any(y <= a or x >= b for x, y, *_ in spans)

        for a, b, name in names:
            if ctx_cues or ctx_films or apart(a, b, cues) or apart(a, b, films):
                out.append((a, b, name, g["of"]))
        for a, b, film in films:
            if ctx_cues or ctx_names or ctx_films or apart(a, b, cues) or apart(a, b, names) \
                    or apart(a, b, [f for f in films if f[:2] != (a, b)]):
                out.append((a, b, film, g["of"]))
    return out


def _character_keys() -> set[str]:
    return {key(n) for g in characters() for n in (*g["names"], *g["films"])}


def foreign_marks(text: str | None, own: list[str], ok_text: str = "", context: str = "") -> list[str]:
    """The guarded marks in `text` that aren't the item's own (WO51 §3: "Disney" on a Relibeauty costume), then the
    character names that are the character there (WO74 7c, `character_hits`: "Belle" on the same costume) — neither
    when the item's own brand, label or a collab its label shows is the mark, the name or the name's owner (a licensed
    Disney costume keeps its Belle). `context`: the text a hashtag's character context is read from."""
    t = _fold(text or "")
    found = []
    for mark in marks():
        if _mark_re(mark).search(t) and not own_mark(mark, own, ok_text):
            if not any(key(mark) in key(f) for f in found):      # "Disney" inside "Disney Princess" counted once
                found.append(mark)
    for _a, _b, name, owner in character_hits(text, own, context):
        if name not in found and not own_mark(name, own, ok_text) and not (owner and own_mark(owner, own, ok_text)):
            found.append(name)
    return found


STYLE_SUFFIX = r"(?:['’]s)?(?:[\s\-]*(?:style|inspired|like|look|type|dupe|themed|esque))?"   # "Belle's", "-inspired"
STYLE_PREFIX = re.compile(r"(?<![a-z0-9])(?:inspired\s+by|in\s+the\s+style\s+of|a\s+la)\s+$", re.I)  # "inspired by …"


def _cut(text: str, spans: list[tuple[int, int]]) -> str:
    """`text` without these spans of its folded form (the same positions), each widened to the "-inspired" / "-style"
    / possessive after it and the "inspired by" before it; a cut that began a sentence leaves its next word
    capitalised ("Belle-inspired princess costume…" → "Princess costume…")."""
    folded = _fold(text)
    tail = re.compile(STYLE_SUFFIX + r"(?![a-z0-9])", re.I)
    wide = []
    for a, b in spans:
        m = tail.match(folded, b)
        b = m.end() if m else b
        p = STYLE_PREFIX.search(folded[:a])
        wide.append((p.start() if p else a, b))
    merged: list[list[int]] = []
    for a, b in sorted(wide):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    out = text
    for a, b in reversed(merged):
        before, after = out[:a], out[b:]
        if re.search(r"(?:\A|\n|[.!?]\s)\s*\Z", before):
            after = after.lstrip(" \t-,;:")
            after = after[:1].upper() + after[1:]
        out = before + after
    return out


def strip_marks(text: str | None, found: list[str], own: list[str] | None = None, context: str = "") -> str:
    """`text` without the marks found (and a "-style" / "-inspired" / "inspired by" that leaned on one, a possessive):
    "Disney Belle Princess Costume" → "Princess Costume" (WO74 7c: Belle in a costume's context too, only where it is
    the character — `own` and `context` as for foreign_marks). Spacing and punctuation tidied; line breaks kept; a
    sentence the cut began starts with a capital."""
    out = text or ""
    chars = _character_keys()
    named = {key(n) for n in found if key(n) in chars}
    if named:                    # first, while the marks that make their context ("Disney") are still in the text
        out = _cut(out, [(a, b) for a, b, name, _ in character_hits(out, own, context) if key(name) in named])
    for mark in [m for m in found if key(m) not in named]:
        out = _cut(out, [m.span() for m in _mark_re(mark).finditer(_fold(out))])
    lines = []
    for line in out.split("\n"):
        line = re.sub(r"#(?=\s|$)", "", line)                            # a hashtag left empty (before the spacing:
        line = re.sub(r"[ \t]{2,}", " ", line)                           # "#relibeauty #yellow", not two spaces)
        line = re.sub(r"\s+([,.;:!?])", r"\1", line)
        line = re.sub(r"^[\s,;:\-–—]+|[\s,;:\-–—]+$", "", line)
        line = re.sub(r"\(\s*\)", "", line)
        line = re.sub(r"(?<=\w)\s+x\s*$|^\s*x\s+(?=\w)", "", line)      # a collab's "x" left hanging
        lines.append(line.strip())
    return "\n".join(lines)


def guard(text: str | None, own: list[str], ok_text: str = "", context: str = "") -> tuple[str, list[str]]:
    """(the text without the marks that aren't the item's own, those marks)."""
    found = foreign_marks(text, own, ok_text, context)
    return (strip_marks(text, found, own, context) if found else (text or "")), found


def own_names(brand: str | None, label: str | None = None, owner: str | None = None,
              aliases: "Aliases | None" = None) -> list[str]:
    """The item's own brand names for the guard: the brand, the label's text, her answer, and their aliases."""
    names = candidates(brand, label, aliases)
    if owner and owner.strip().lower() not in ("none", "no brand"):
        names += [n for n in candidates(owner, None, aliases) if key(n) not in {key(x) for x in names}]
    return names


def for_settings(s) -> "Aliases":
    """The aliases of these settings' learned file (paths.brand_aliases), over the curated one."""
    return Aliases(s.path("brand_aliases") if s.get("paths.brand_aliases") else None)


def _load(path: Path | None) -> dict[str, str]:
    if path is None or not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    except (ValueError, yaml.YAMLError):
        return {}
    if isinstance(data, dict) and isinstance(data.get("aliases"), dict):
        data = data["aliases"]
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if k and v and not str(k).startswith("_")}


class Aliases:
    """A reading → the name shops list: SEED, the curated file, a legacy data/brand_aliases.yaml, then the learned file
    (the later wins)."""

    def __init__(self, path: Path | None, curated: Path | None = CURATED):
        self.path, self.curated = path, curated

    def table(self) -> dict[str, str]:
        legacy = self.path.with_name("brand_aliases.yaml") if self.path is not None else None
        merged = {**SEED, **_load(self.curated), **_load(legacy), **_load(self.path)}
        return {key(k): v for k, v in merged.items() if key(k)}

    def alias(self, name: str | None) -> str | None:
        """The name shops list for this reading, or None when the files have none."""
        return self.table().get(key(name)) if name else None

    def spell(self, brand: str | None) -> str | None:
        """The name shops list for our brand, or the brand as it is."""
        return (self.alias(brand) or brand) if brand else brand

    def learn(self, ours: str, theirs: str, owner: bool = False) -> bool:
        """Remember `ours` → `theirs` (True when it was new). The owner's correction ("brand Alo Yoga" on a card: the
        label's text → her name) is always kept; anything else only when it is another spelling of the same name."""
        if not ours or not theirs or ours == theirs or self.path is None or self.table().get(key(ours)) == theirs:
            return False
        if not owner and not spelling_of(ours, theirs):
            return False
        data = _load(self.path)
        data[ours] = theirs
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(dict(sorted(data.items(), key=lambda kv: kv[0].lower())), indent=1,
                                        ensure_ascii=False) + "\n", encoding="utf-8")
        return True
