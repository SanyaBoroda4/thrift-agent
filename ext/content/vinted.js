// Thrift crosslister (WO32): Vinted's upload form, in its order — photos, title, description, category (the leaf by its
// id, else the tree walked by its path), brand (its own list, exact or the clean form only), size, condition, colours
// (≤ 2), materials (≤ 3), the skirt length Skirts require, price, the package size. Recorded live (2026-10-06): each
// field is a readonly input opening a "-dropdown-content" / "-grid-content" / "-list-content" panel whose rows are
// [role=button] (a category branch), [role=radio] (a leaf, a condition) or [role=checkbox] (a size, a colour, a
// material), a "Suggested" group above the full list; the package size is a cell per size with its radio, the chosen
// one turning role=presentation (Vinted picks a "Recommended" one by itself). A row already chosen is never clicked
// again. The values are read back from the inputs. Promotion offers are closed, never accepted.
(function () {
  const T = globalThis.Thrift;
  const S = () => T.selectors.vinted.steps;
  const PACKAGE = { X_SMALL: "extra small", SMALL: "small", MEDIUM: "medium", LARGE: "large" };

  const escape = () => {
    const target = document.activeElement || document.body;
    target.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
  };

  async function open(name) {
    const input = await T.need(S()[name].selectors, name);
    // its panel shows: the chevron up, rows, or (the brand) its search box — clicked again when it didn't (live
    // 2026-10-27: the pink biker shorts' brand panel stayed shut after one click and no brand row could show)
    const shown = () => isOpen(input) || (S()[name].search && T.$$(S()[name].search).some(T.visible));
    for (let i = 0; i < 3 && !shown(); i++) {
      await T.click(input);
      await T.until(shown, 2000);
    }
    return input;
  }

  // A row's own words: its title cell when it has one (Vinted's rows carry a title and sometimes a description).
  const rowText = (r) => (T.$(S().rows.title, r) || r).textContent.replace(/\s+/g, " ").trim();

  // `also`: the row's other names (a category branch Vinted renamed, selectors.json category.renamed).
  async function clickRow(text, timeout = 8000, { st = null, name = null, also = [] } = {}) {
    let texts = [];
    const want = [text, ...also].map(T.norm);
    let found = await T.until(() => {                    // the row, as soon as the panel shows it
      const rows = T.$$(S().rows.selectors).filter(T.visible);
      texts = rows.map(rowText);
      const i = texts.findIndex((t) => want.includes(T.norm(t)) || want.includes(T.norm(t.split(" | ")[0])));
      return i >= 0 ? { row: rows[i], shown: texts[i] } : null;
    }, timeout);
    if (!found && st && name) {                          // WO52 §2: the site's new wording for our value, by the model
      const rows = T.$$(S().rows.selectors).filter(T.visible);
      const i = rows.length ? await T.aiOption(st, name, text, rows, rowText) : -1;
      if (i >= 0) found = { row: rows[i], shown: rowText(rows[i]) };
    }
    if (!found) {
      await T.screenshot(`menu-${T.norm(text).replace(/[^a-z0-9]+/g, "-").slice(0, 30)}`);   // the open list
      throw new Error(`no '${text}' (offered: ${texts.slice(0, 8).join(", ")})`);
    }
    if (found.row.getAttribute("aria-checked") !== "true") await T.click(found.row);   // chosen already: leave it
    await T.sleep(120);
    return found.shown;
  }

  // The category: the tree level by level; at every level the leaf by its id when it shows (a leaf row is a radio, a
  // branch a button: recorded 2026-10-06). A branch Vinted renamed (live 2026-11-27 12:22 AM, the Southern Tide
  // sweater: "no 'Jumpers & sweaters' (offered: Outerwear, Sweaters and sweatshirts, …)") — its new name from
  // selectors.json category.renamed, else the model's reading of the site's new wording (WO52 §2, the row only when it
  // IS our branch reworded). The leaf clicked by its id is ours whatever Vinted calls it now (`st.leafById`).
  // A level of the category panel as text (its Suggested group and the tree's rows): a branch that opened changes it.
  const levelKey = () => T.$$(S().rows.selectors).filter(T.visible).map(rowText).join("\n");
  // Enter on a row (Vinted's cells are focusable, tabindex=0): the keyboard's own way into a branch.
  const pressEnter = (el) => {
    const at = { key: "Enter", code: "Enter", bubbles: true, cancelable: true };
    el.focus?.();
    el.dispatchEvent(new KeyboardEvent("keydown", at));
    el.dispatchEvent(new KeyboardEvent("keyup", at));
  };
  // Live 2026-11-28 10:04 AM (the Club Monaco sweater) and 2026-11-29 12:01 PM (the Polo tee, its leaf 1807 not among
  // the suggestions, Vinted's own pick 1806 pre-chosen): a branch clicked stayed where it was — "no 'Clothing'
  // (offered: Women, Men, Kids, …)" — and the relist was refused with the old listing already deleted. The level must
  // change after a branch's click; when it doesn't, the row is pressed again: Enter on it, then a click on its title.
  async function branchOpened(st, name, also, before) {
    if (await T.until(() => levelKey() !== before || null, 2500)) return true;
    const want = [name, ...also].map(T.norm);
    for (const how of ["Enter", "its title"]) {
      const row = T.$$(S().rows.selectors).filter(T.visible).find((r) => want.includes(T.norm(rowText(r))));
      if (!row) return levelKey() !== before;
      if (how === "Enter") pressEnter(row);
      else await T.click(T.$(S().rows.title, row) || row);
      if (await T.until(() => levelKey() !== before || null, 2500)) {
        st.notes.push(`category: '${name}' opened on a second press (${how})`);
        return true;
      }
    }
    return false;
  }

  async function walkCategory(st, f) {
    try {
      await walkTree(st, f);
    } catch (e) {
      if (!/^no '/.test(String(e && e.message))) throw e;
      // the walk lost its way: the panel closed, opened afresh, walked once more (a second "no …" is the answer)
      st.notes.push(`category: ${String(e.message).slice(0, 120)} — the panel opened again`);
      escape();
      await T.sleep(500);
      await walkTree(st, f);
    }
  }

  async function walkTree(st, f) {
    await open("category");
    const leafSel = S().category.leaf.map((s) => s.replace("{id}", f.category_id));
    const parts = (f.category_path || "").split(" > ");
    const renamed = S().category.renamed || {};
    st.leafById = null;
    for (let k = 0; ; k++) {
      // our leaf by its id — in the tree, or in Vinted's "Suggested" group above it (#catalog-suggestion-<id>: live
      // 2026-11-28 10:04 AM the Club Monaco sweater's leaf was suggested AND already chosen there; the walk from the
      // top then lost its way and the sweater's relist was refused). A leaf already chosen is never clicked again.
      const leaf = T.$$(leafSel).find(T.visible);
      if (leaf) {
        if (leaf.getAttribute("aria-checked") !== "true") await T.click(leaf);
        st.leafById = true;
        break;
      }
      if (k >= parts.length) throw new Error(`the leaf ${f.category_id} isn't under ${f.category_path}`);
      const also = [].concat(renamed[parts[k]] || []);
      const before = levelKey();
      await clickRow(parts[k], 8000, { st, name: "category", also });
      if (k < parts.length - 1) await branchOpened(st, parts[k], also, before);   // a branch: its level must show
    }
    await T.until(() => valueOf("category").trim(), 3000);   // the field shows the leaf
    if (st.leafById) st.leafById = valueOf("category").trim();
    T.picked(st, "category", f.category_path, valueOf("category"));
    escape();
  }

  // The package sizes: a cell each, its name in the title's own span ("Recommended" is a badge beside it).
  const packageCells = () => T.$$(S().package.cells).filter(T.visible);
  const cellName = (c) => T.norm((T.$(S().package.title, c) || c).textContent);
  const chosenPackage = () => {
    const cell = packageCells().find((c) => T.$(S().package.radio, c)?.checked);
    if (!cell) return null;
    return Object.keys(PACKAGE).find((k) => PACKAGE[k] === cellName(cell)) || cellName(cell);
  };

  // WO35: the seller's newest items from Vinted's own JSON (/api/v2/wardrobe/<member>/items?order=newest_first) —
  // [{url, title, id}], [] when it can't be read.
  async function wardrobe(member) {
    const path = String(S().wardrobe?.url || "/api/v2/wardrobe/{member}/items?order=newest_first&per_page=40&page=1")
      .replace("{member}", encodeURIComponent(member));
    try {
      const r = await fetch(new URL(path, location.origin).href, { credentials: "include",
                                                                   headers: { Accept: "application/json" } });
      if (!r.ok) return [];
      const data = await r.json();
      return (data.items || []).filter((x) => x && x.id).map((x) => ({
        id: String(x.id), title: String(x.title || ""), text: String(x.title || ""),
        url: x.url ? new URL(x.url, location.origin).href : `${location.origin}/items/${x.id}`,
        ...itemFacts(x),
      }));
    } catch (e) {
      return [];
    }
  }

  // WO45 follow-up: what one wardrobe item says about itself — its price, its state, and its photo count when the
  // JSON carries the photos (a list) or a count; null when it doesn't (then the edit page is the only count). The
  // first item's keys are reported once (`shape`) so the live JSON's names are known.
  const itemFacts = (x) => ({
    price: x.price?.amount ?? x.price ?? null,
    is_reserved: !!x.is_reserved, is_hidden: !!x.is_hidden, is_closed: !!x.is_closed, is_draft: !!x.is_draft,
    photos: Array.isArray(x.photos) ? x.photos.length : (Number.isInteger(x.photos_count) ? x.photos_count
      : Number.isInteger(x.photo_count) ? x.photo_count : null),
    // WO56 §0.3: why a closed item closed (the wardrobe carries item_closing_action): a closed one that didn't close by
    // a sale is no sale (the Mac takes the other sites' listings down only for a sale)
    closing: x.item_closing_action != null && x.item_closing_action !== "" ? String(x.item_closing_action) : null,
    // 2026-11-27: her hand edits are the item's own — the brand the listing shows (a string, or Vinted's object)
    brand: typeof x.brand === "string" ? x.brand : (x.brand?.title ?? x.brand_title ?? null),
    // WO73: the first photo's address — her own listings compared with her Poshmark ones by the photo, never the title
    ...((() => {
      const p = x.photo || (Array.isArray(x.photos) ? x.photos[0] : null);
      const u = p && (p.full_size_url || p.url);
      return typeof u === "string" && u ? { cover: u } : {};
    })()),
  });

  // WO56 §0.3: the wardrobe JSON read to its END. Until WO56 a fixed 5 pages of 96 (`page=` swapped by a pattern that
  // also matched `per_page=`); now Vinted's own pagination decides — `pagination.total_pages` when it gives it, else a
  // page shorter than its `per_page` — and the guards: a page that adds no item not seen before (Vinted repeating a
  // page) ends it, and so does WARDROBE_CAP pages (said in `note`, `complete` false). `pick(items)` ends it early with
  // what it found (one listing looked for). Throws on an HTTP error (the caller says what it was).
  const WARDROBE_PER_PAGE = 96;
  const WARDROBE_CAP = 60;                     // 60 × 96 = 5,760 listings: past any shop of hers, never an endless loop
  async function wardrobePages(member, { pick = null, cap = WARDROBE_CAP } = {}) {
    const base = String(S().wardrobe?.url || "/api/v2/wardrobe/{member}/items?order=newest_first&per_page=40&page=1")
      .replace("{member}", encodeURIComponent(member));
    const seen = new Set();
    const items = [];
    let shape = null, total = null, pages = 0, complete = false, note = null, found = null;
    for (let n = 1; n <= cap; n++) {
      const url = new URL(base, location.origin);
      url.searchParams.set("per_page", String(WARDROBE_PER_PAGE));
      url.searchParams.set("page", String(n));
      const r = await fetch(url.href, { credentials: "include", headers: { Accept: "application/json" } });
      if (!r.ok) throw new Error(`Vinted's data answered HTTP ${r.status} (page ${n})`);
      const data = await r.json();
      const list = Array.isArray(data?.items) ? data.items : [];
      const pg = data?.pagination || {};
      pages = n;
      if (Number.isInteger(pg.total_entries)) total = pg.total_entries;
      if (!shape && list[0]) shape = Object.keys(list[0]).slice(0, 40);
      let fresh = 0;
      for (const x of list) {
        if (!x || x.id == null || seen.has(String(x.id))) continue;
        seen.add(String(x.id));
        items.push(x);
        fresh++;
      }
      if (pick && (found = pick(list))) break;
      const per = Number.isInteger(pg.per_page) && pg.per_page > 0 ? pg.per_page : WARDROBE_PER_PAGE;
      const last = Number.isInteger(pg.total_pages) ? n >= pg.total_pages : list.length < per;
      if (last || !list.length) {
        complete = true;
        break;
      }
      if (!fresh) {
        note = `page ${n} brought no listing not seen before (Vinted repeated a page) — stopped there`;
        break;
      }
      if (n === cap) note = `stopped at the cap of ${cap} pages (${items.length} listings read)`;
    }
    if (complete && total != null && items.length < total) {
      note = `${items.length} of the ${total} listings Vinted counts were read`;
    }
    return { items, shape, total, pages, complete, note, found };
  }

  // Every wardrobe item: one JSON call a page, every page — the bulk read of every listing's price, state and photo
  // count, never a listing page each (WO45 follow-up: the owner, "looks like a bot"; WO56: to the end of the shop).
  async function wardrobeAll(member) {
    const all = await wardrobePages(member);
    return { items: all.items.map((x) => ({ id: String(x.id), title: String(x.title || ""), ...itemFacts(x) })),
             shape: all.shape, total: all.total, pages: all.pages, complete: all.complete, note: all.note };
  }

  // WO41: ONE of the seller's listings in Vinted's own JSON, by its id (the price drop reads its price and whether
  // it is reserved / hidden / closed): the wardrobe's pages, newest first, until it shows (WO56: every page, no
  // longer 5 of 96 at most — her shop passed 192 listings on 2026-11-09).
  async function wardrobeItem(member, id) {
    const all = await wardrobePages(member, { pick: (list) => list.find((i) => String(i?.id) === String(id)) });
    const x = all.found;
    if (!x) return null;
    return { id: String(x.id), title: String(x.title || ""), price: x.price ?? null,
             is_reserved: !!x.is_reserved, is_hidden: !!x.is_hidden, is_closed: !!x.is_closed,
             is_draft: !!x.is_draft,
             // WO52 follow-up: the buyers' interest — likes and views as Vinted counts them (null: not given)
             favourite_count: x.favourite_count ?? x.favourites_count ?? null, view_count: x.view_count ?? null,
             // WO52 follow-up: the photos' ids and file names — an inbox entry names its item only by its photos
             photo_keys: [...(x.photos || []), x.photo].filter(Boolean)
               .flatMap((p) => [p.id, String(p.url || p.full_size_url || "").split("?")[0].split("/").pop()])
               .filter((k) => k !== undefined && k !== null && String(k).length > 2).map(String) };
  }

  // ---- WO72: the sold orders and ONE sale's status, read only

  const getJson = async (path) => {
    const r = await fetch(new URL(path, location.origin).href, { credentials: "include",
                                                                 headers: { Accept: "application/json" } });
    if (!r.ok) return { http: r.status };
    try { return { http: r.status, data: await r.json() }; } catch (e) { return { http: r.status, error: "not JSON" }; }
  };

  // The sold orders' JSON from one address, page by page (its own pagination, else until a short page), 5 pages at
  // most (WO65): {orders} or {why: "<address shape> → <HTTP status>"}.
  async function ordersJson(first) {
    const orders = [];
    const seen = new Set();
    for (let page = 1; page <= 5; page++) {
      const url = new URL(first, location.origin);
      url.searchParams.set("page", String(page));
      const got = await getJson(url.pathname + url.search);
      if (!got.data) {
        if (page === 1) return { why: `${T.keysShape(url.href)} → ${got.http}${got.error ? ` ${got.error}` : ""}` };
        break;
      }
      const list = (got.data.my_orders || got.data.orders || []).filter((o) => o && (o.transaction_id || o.id));
      if (page === 1 && !Array.isArray(got.data.my_orders) && !Array.isArray(got.data.orders)) {
        return { why: `${T.keysShape(url.href)} → ${got.http} without an order list` };
      }
      for (const o of list) {
        const id = String(o.transaction_id || o.id);
        if (seen.has(id)) continue;
        seen.add(id);
        orders.push({
          order_id: id, title: String(o.title || "").slice(0, 200) || null,
          price: o.price && o.price.amount != null ? String(o.price.amount) : null, sold_at: o.date || null,
          status_text: String(o.status || "").slice(0, 120) || null,
        });
      }
      const pg = got.data.pagination || {};
      const per = Number(url.searchParams.get("per_page")) || 20;
      if ((pg.total_pages && page >= Number(pg.total_pages)) || list.length < per) break;
    }
    return { orders };
  }

  // the page's resource timings (the requests it made), [] where the browser keeps none
  const resourcesSeen = () => (typeof performance !== "undefined" && typeof performance.getEntriesByType === "function"
    ? performance.getEntriesByType("resource") : []);

  // The "My orders" list as the page draws it (live 2026-11-29: [data-testid=my-orders-list] / my-orders-item, its
  // title my-orders-item--title, an infinite scroll, the first page drawn with the page — no JSON call for it): each
  // row's title and its status words only (T.statusTexts — any other text in a row could be the buyer's name), a
  // transaction id only when the row links one; scrolled to its end (10 times at most). The page's own JSON calls made
  // while scrolling are named (shapes, the query's keys only).
  async function ordersDrawn(conf) {
    const rowSel = conf.row || "[data-testid='my-orders-item']";
    const titleSel = conf.title || "[data-testid='my-orders-item--title']";
    const listSel = conf.list || "[data-testid='my-orders-list']";
    const moreSel = conf.more || "[data-testid='infinite-scroll']";
    await T.until(() => T.$(listSel) || T.$$(rowSel).length > 0 || null, 15000);
    await T.quiet(600, 4000);
    const before = new Set(resourcesSeen().map((e) => e.name));
    let turns = 0;
    let complete = false;
    for (; turns < 10; turns++) {
      const count = T.$$(rowSel).length;
      const end = T.$(moreSel) || T.$$(rowSel).pop();
      if (!end || !count) { complete = true; break; }
      if (end.scrollIntoView) end.scrollIntoView({ block: "end" });          // its infinite scroll draws more
      const grew = await T.until(() => (T.$$(rowSel).length > count) || null, 3000);
      if (!grew) { complete = true; break; }
    }
    const calls = [...new Set(resourcesSeen()
      .filter((e) => ["fetch", "xmlhttprequest"].includes(e.initiatorType) && !before.has(e.name) && T.readable(e.name))
      .map((e) => T.keysShape(e.name)))].slice(0, 6);
    const rows = [];
    const seen = new Set();
    for (const row of T.$$(rowSel)) {
      const title = (T.$(titleSel, row)?.textContent || "").replace(/\s+/g, " ").trim().slice(0, 200);
      const leaves = [...row.querySelectorAll("*")].filter((n) => !n.childElementCount).map((n) => n.textContent);
      const words = T.statusTexts(leaves, 120).filter((t) => t !== title);
      const href = [row, ...row.querySelectorAll("a[href]")].map((a) => a.href || a.getAttribute?.("href") || "")
        .find((h) => /\/transactions\/\d+/.test(h)) || "";
      const tid = (href.match(/\/transactions\/(\d+)/) || [])[1] || null;
      const key = tid || `${title}|${words.join(" · ")}`;
      if (seen.has(key)) continue;
      seen.add(key);
      rows.push({ order_id: tid, title: title || null, status_text: words.join(" · ").slice(0, 120) || null,
                  price: null, sold_at: null });
    }
    return { rows, turns, complete, calls, list: !!T.$(listSel) };
  }

  // The inbox list's unread flags ({ok, flags: Map(conversation id → {unread, updated_at, photos}), error}) — the
  // LIST, never a conversation: it marks nothing read. Its entries' text never leaves this function.
  async function inboxFlags(pages = 3) {
    const tpl = String(T.selectors.vinted.inbox?.url || "/api/v2/inbox?page={n}&per_page=50");
    const flags = new Map();
    for (let page = 1; page <= pages; page++) {
      const got = await getJson(tpl.replace("{n}", String(page)));
      if (!got.data) return { ok: false, flags, error: `HTTP ${got.http}` };
      const list = got.data.conversations || got.data.inbox || [];
      if (!Array.isArray(list)) return { ok: false, flags, error: "no conversation list in the answer" };
      for (const c of list) {
        if (!c || c.id == null) continue;
        flags.set(String(c.id), { unread: c.unread === true, updated_at: c.updated_at ?? null,
                                  photos: (c.item_photos || []).flatMap((p) => p ? [p.id, String(p.url || p.full_size_url || "")
                                    .split("?")[0].split("/").pop()] : []).filter((k) => k != null && String(k).length > 2)
                                    .map(String) });
      }
      const pg = got.data.pagination || {};
      if ((pg.total_pages && page >= Number(pg.total_pages)) || list.length < 50) break;
    }
    return { ok: true, flags };
  }

  // ONE transaction's status, read only (selectors.json vinted.transaction.json): its status and its parcel's — the
  // words, the codes, their times — and its conversation's id (compared with the inbox list here, never sent on).
  async function transactionOf(tid) {
    const tpl = String(T.selectors.vinted.transaction?.json || "/api/v2/transactions/{id}");
    const got = await getJson(tpl.replace("{id}", encodeURIComponent(tid)));
    if (!got.data) return { error: `Vinted's transaction answered ${got.http}${got.error ? ` (${got.error})` : ""}` };
    const t = got.data.transaction && typeof got.data.transaction === "object" ? got.data.transaction : got.data;
    const ship = t.shipment && typeof t.shipment === "object" ? t.shipment : {};
    return { status: t.status ?? null, status_title: typeof t.status_title === "string" ? t.status_title : null,
             updated_at: t.status_updated_at ?? null, shipment_status: ship.status ?? null,
             shipment_title: typeof ship.status_title === "string" ? ship.status_title : null,
             shipment_updated_at: ship.status_updated_at ?? null,
             thread: t.user_msg_thread_id ?? t.conversation_id ?? null,
             item_ids: [t.item_id, ...((t.order && t.order.item_ids) || [])].filter((x) => x != null).map(String) };
  }

  // A sale with no transaction id: the transaction its conversation names — the conversations about the listing (by
  // its photos) newest first; one with an unread message is never opened ({unread: true}); a read one's JSON is read
  // (its `transaction`), 6 at most. {tid} | {unread} | {note}.
  async function conversationOf(sale, inbox) {
    if (!inbox.ok) return { note: `the inbox couldn't be read (${inbox.error})` };
    const tpl = String(T.selectors.vinted.conversation?.json || "/api/v2/conversations/{id}");
    const since = Date.parse(sale.sold_at || "") - 4 * 86400000;
    const recent = [...inbox.flags.entries()].filter(([, f]) => !(Date.parse(f.updated_at || "") < since));
    let unreadSeen = false;
    let opened = 0;
    for (const [id, f] of recent) {
      if (opened >= 6) break;
      if (f.unread) { unreadSeen = true; continue; }        // never opened: it would show as read to her
      opened++;
      const got = await getJson(tpl.replace("{id}", encodeURIComponent(id)));
      const c = got.data && (got.data.conversation || got.data);
      const tx = c && c.transaction && typeof c.transaction === "object" ? c.transaction : null;
      const items = [tx && tx.item_id, ...((c && c.item_ids) || []), ...(((c && c.items) || []).map((x) => x && x.id))]
        .filter((x) => x != null).map(String);
      if (tx && tx.id != null && sale.listing_id && items.includes(String(sale.listing_id))) return { tid: String(tx.id) };
    }
    // an unread one may be this sale's: never opened to find out
    return unreadSeen ? { unread: true, maybe: true }
      : { note: `${opened} read conversation(s) opened: none is this sale's` };
  }

  // WO56 §0.3: ONE listing's own state from Vinted's item JSON — never from its absence in the wardrobe. The address
  // is ext/selectors.json's vinted.item_details (the architect's read of 2026-11-09: the Tory Burch loafers'
  // /api/v2/items/10356602078/details answered 404 "Content not found" while the wardrobe's 192 entries lacked it).
  // "gone" only on a 404 / 410; an item that answers is live, sold (closed, not by a delete), hidden or a draft; any
  // other answer is "unknown" — never gone.
  const politely = (ms) => new Promise((resolve) => setTimeout(resolve, ms * T.timeoutScale));
  async function itemState(id) {
    const tpl = String(T.selectors.vinted.item_details?.json || "/api/v2/items/{id}/details");
    let r;
    try {
      r = await fetch(new URL(tpl.replace("{id}", encodeURIComponent(id)), location.origin).href,
                      { credentials: "include", headers: { Accept: "application/json" } });
    } catch (e) {
      return { state: "unknown", detail: String(e && e.message ? e.message : e).slice(0, 80) };
    }
    if (r.status === 404 || r.status === 410) return { state: "gone", http: r.status, how: "Vinted's item data" };
    if (!r.ok) return { state: "unknown", http: r.status };
    let data = null;
    try { data = await r.json(); } catch (e) { /* below */ }
    const x = data && typeof data === "object" ? (data.item && typeof data.item === "object" ? data.item : data) : null;
    if (!x || x.id == null) return { state: "unknown", http: r.status, detail: "no item in Vinted's answer" };
    const facts = itemFacts(x);
    const closing = String(x.item_closing_action ?? "").toLowerCase();
    const state = facts.is_closed ? (closing && !/sold/.test(closing) ? "gone" : "sold")
      : facts.is_hidden ? "hidden" : facts.is_draft ? "draft" : "live";
    return { state, http: r.status, how: "Vinted's item data", photos: facts.photos,
             price: facts.price != null ? String(facts.price) : null, closing: closing || null };
  }

  // WO56 §0.3: the listings the bulk read lacked, each read by its own data, in ONE job from the member page. A
  // listing known live is read first (`job.control`, else the wardrobe's newest): a 404 is believed only when that
  // one answers as an item — a wrong address would answer 404 for every listing.
  async function statesOf(job, member) {
    let control = job.control && job.control.key ? job.control : null;
    if (!control && member) {
      try {
        const first = (await wardrobePages(member, { cap: 1 })).items[0];
        if (first) control = { key: String(first.id), url: `${location.origin}/items/${first.id}` };
      } catch (e) { /* no control: no 404 is believed */ }
    }
    const checked = control ? await itemState(control.key) : { state: "unknown", detail: "no listing known live" };
    const trusted = ["live", "sold", "hidden", "draft"].includes(checked.state);
    const states = {};
    const want = (job.states || []).filter((x) => x && x.key);
    for (const [i, x] of want.entries()) {
      if (i) await politely(400);                     // one item at a time, a breath between (a person's pace)
      let st = await itemState(x.key);
      if (st.state === "gone" && !trusted) {
        st = { ...st, state: "unknown", detail: `${st.http}, but the listing known live (${control?.key || "none"}) `
          + `didn't answer as an item either (${checked.http || checked.detail || checked.state})` };
      }
      states[x.key] = st;
      if (i % 10 === 9) T.emit({ event: "progress", job_id: job.job_id, what: `own data: ${i + 1} of ${want.length}` });
    }
    return { states, control: control ? { ...control, ...checked } : null, trusted, source: "own" };
  }

  async function pick(st, name, value, { optional = false } = {}) {
    const input = await open(name);
    let shown;
    try {
      shown = await clickRow(value, 8000, { st, name });
    } catch (e) {
      if (!optional) throw e;
      (st.left[name] = st.left[name] || []).push(value);   // WO36 §3: left empty — never another row
      st.notes.push(`${name}: ${e.message} — left empty`);
      await close(input);
      return;
    }
    if (name === "condition") await answerUnused(st, value, 2500);
    T.picked(st, name, value, shown);
    await close(input);
    if (name === "condition") await answerUnused(st, value, 0);
  }

  // WO71 (live 2026-11-27 8:24 PM, the J. Crew pants refused: "Fill in condition to continue"): choosing "New without
  // tags" now opens Vinted's "Item must be unused" dialog ([data-testid=new-without-tags-education-modal], its actions
  // [Keep New without tags] [Change to Very good]) — the condition takes only once it is answered. Ours IS new without
  // tags (the facts say so: NWOT): "Keep New without tags", pressed once. Asked for any other condition → an error.
  const unusedDialog = () => T.$$(S().nwot_modal?.dialog || "[data-testid='new-without-tags-education-modal']")
    .find(T.visible) || null;
  async function answerUnused(st, value, waitMs) {
    // waited for only until the dialog comes OR the choice shows it took (then none is coming) — never the whole
    // wait on a form that asks nothing (a hidden tab's timers are ≥ 1 s)
    const took = () => T.norm(valueOf("condition")).includes(T.norm(String(value || ""))) ? "took" : null;
    if (waitMs && /new without tags/i.test(String(value || ""))) await T.until(() => unusedDialog() || took(), waitMs);
    const dialog = unusedDialog();
    if (!dialog) return false;
    if (!/new without tags/i.test(String(value || ""))) {
      throw new Error(`condition: Vinted asks "Item must be unused", but ours is '${value}'`);
    }
    const word = T.norm(S().nwot_modal?.keep || "Keep New without tags");
    const keep = T.$$("button", dialog).find((b) => T.norm(b.innerText || b.textContent || "") === word);
    if (!keep) throw new Error("condition: the \"Item must be unused\" dialog has no \"Keep New without tags\"");
    await T.click(keep);
    await T.until(() => (!dialog.isConnected || !T.visible(dialog) ? true : null), 5000);
    st.notes.push("condition: Vinted asked \"Item must be unused\" — kept New without tags (it is)");
    return true;
  }

  // WO51 (live 2026-11-01): Vinted rebuilt its form — every dropdown is now a <button> (a Radix menu trigger) whose
  // choice is drawn in its `<testid>--value` span ("Select a size" while none, the button marked data-placeholder);
  // its .value is always "". A field's value is what it SHOWS (T.fieldValue); the old <input>s still read as before.
  const valueOf = (name) => T.fieldValue(T.field(name, S()[name]?.selectors)) || "";   // WO52: a healed field too
  // WO36 §4: a field's values as it shows them (a multi-select lists its choices, comma-separated)
  const valuesOf = (name) => valueOf(name).split(",").map((x) => x.trim()).filter(Boolean);

  // WO36 §4: a multi-select set to exactly our values, once — the rows checked that aren't ours unchecked, ours checked
  async function setMulti(st, name, want) {
    const input = await open(name);
    for (const row of T.$$(S().rows.selectors).filter(T.visible)) {
      const ours = want.some((w) => T.norm(rowText(row)) === T.norm(w));
      const on = row.getAttribute("aria-checked") === "true";
      if (on !== ours) {
        await T.click(row);
        await T.sleep(120);
      }
    }
    await close(input);
  }

  // A field's panel state is its chevron (recorded 2026-10-06: <field>-chevron-up while open, -chevron-down when closed,
  // inside the field's toggle [role=button]). A multi-select's panel stays open after a pick and Escape doesn't close it
  // (the material panel was left open over the price): it is closed with its toggle — so none is left over Upload.
  const baseOf = (input) => (input.getAttribute("data-testid") || "").replace(/-input$/, "");
  const chevronUp = (base) => base && document.querySelector(`[data-testid='${base}-chevron-up']`);
  const isOpen = (input) => {
    const expanded = input.getAttribute && input.getAttribute("aria-expanded");      // WO51: the new <button>s
    if (expanded === "true" || input.getAttribute?.("data-state") === "open") return true;
    if (expanded === "false") return false;
    const base = baseOf(input);
    if (chevronUp(base)) return true;
    if (base && document.querySelector(`[data-testid='${base}-chevron-down']`)) return false;
    return T.$$(S().rows.selectors).some(T.visible);
  };

  async function close(input) {
    escape();
    await T.sleep(60);                                   // React takes the key (a settle, never a throttled timer)
    for (let k = 0; k < 3 && isOpen(input); k++) {       // a multi-select stays open: its own toggle closes it
      const up = chevronUp(baseOf(input));
      await T.click(up?.closest("[role='button']") || up || input);
      await T.until(() => !isOpen(input), 1500);
    }
  }

  // Every panel still open at the end (its chevron up): closed the same way.
  async function closeAll(st) {
    for (const up of T.$$(["[data-testid$='-chevron-up']"])) {
      st.notes.push(`closed the open ${up.getAttribute("data-testid").replace(/-chevron-up$/, "")} panel`);
      await T.click(up.closest("[role='button']") || up);
      await T.until(() => !up.isConnected || up.getAttribute("data-testid")?.endsWith("-chevron-down"), 1500);
    }
    // WO51: a field's <button> still marked open (the form since 2026-11): Escape, then its own toggle
    for (const b of T.$$(["button[data-testid$='-input'][aria-expanded='true']"])) {
      st.notes.push(`closed the open ${b.getAttribute("data-testid").replace(/-input$/, "")} panel`);
      await close(b);
    }
  }

  const noBrandRow = (t) => new RegExp(S().empty_brand.text, "i").test(T.norm(t))
    || /^(no brand( indicated)?|without (a )?brand|unbranded)$/i.test(T.norm(t));

  // Vinted's own "No brand indicated" › "List without brand" (WO35): the brand panel open (opened again when it
  // closed or never opened), its list scrolled to the end, and searched for the empty text, then for a word no brand
  // has — Vinted ends a search's rows with it (live 2026-10-27, the Denim Forum's menu).
  async function noBrandOption() {
    const step = S().empty_brand;
    const visible = () => T.$$(step.selectors).find(T.visible) ||
      T.$$(S().rows.selectors).find((r) => T.visible(r) && noBrandRow(rowText(r)));
    for (const query of ["", "zzqx"]) {
      for (let i = 0; i < 2; i++) {
        if (!T.$$(S().brand.search).some(T.visible)) await open("brand");
        const search = T.$$(S().brand.search).find(T.visible);
        if (search) await T.type(search, query);
        for (const list of T.$$(["[data-testid='brand-select-dropdown-content']"])) list.scrollTop = list.scrollHeight;
        const found = await T.until(visible, 3000);
        if (found) return found;
      }
    }
    return null;
  }

  async function brand(st, f) {
    const names0 = f.brand ? T.brandNames(f) : [];
    const already = valueOf("brand");
    // WO52 §1 (live 2026-11-01, the Forever 21 jacket): Vinted had filled "Forever 21" itself — ours — and the step
    // searched anyway, saw no rows and clicked "List without brand" over it. Vinted's own fill is kept when it is ours.
    const mine = already && names0.find((n) => T.sameBrand(n, already));
    if (mine) {
      T.picked(st, "brand", f.brand, already);
      st.brandChoice = already;
      if (T.brandKey(already) !== T.brandKey(f.brand)) st.guesses.push(T.brandNote(f.brand, already));
      return;
    }
    await open("brand");
    let search = await T.waitFor(S().brand.search, { timeout: 3000 });
    if (!search) {                                       // the panel opened late: once more, then never a guess
      await open("brand");
      search = await T.waitFor(S().brand.search, { timeout: 3000 });
    }
    const field = T.$(S().brand.selectors);
    // WO51 (live 2026-11-01): the search box moved (brand-search--input) and the field became a <button>: typing into
    // it threw "Illegal invocation". Only a real text box is typed into; none → the page changed (a site failure).
    const box = search || (T.typeable(field) && !field.readOnly ? field : null);
    if (!box) {
      await T.screenshot("menu-brand");
      throw new T.SiteChanged("no search box in Vinted's brand panel");
    }
    const names = f.brand ? T.brandNames(f) : [];
    const seen = [];                                     // every brand Vinted offered for our names
    const find = async (query, match) => {               // one search: until the row shows, 5 s at most
      await T.type(box, query);
      let rows = [], texts = [];
      const hit = await T.until(() => {
        rows = T.$$(S().rows.selectors).filter(T.visible);
        texts = rows.map(rowText);
        const i = match(texts);
        return i >= 0 ? { row: rows[i], text: texts[i] } : null;
      }, 5000);
      for (const t of texts) if (!noBrandRow(t) && !seen.includes(t)) seen.push(t);
      return hit;
    };
    const take = async (hit, note) => {
      await T.click(hit.row);
      T.picked(st, "brand", f.brand, hit.text);
      st.brandChoice = hit.text;
      if (note) st.guesses.push(note);
      escape();
    };
    for (const name of names) {
      for (const query of T.spellings(name)) {
        const hit = await find(query, (texts) => texts.findIndex((t) => !noBrandRow(t) && T.sameBrand(t, name)));
        if (hit) return take(hit, T.brandNote(f.brand, hit.text));
      }
    }
    const longer = T.brandChoose(names, seen);           // no exact name: the ONE longer one ("alo" → "Alo Yoga")
    if (longer.choice) {
      const hit = await find(longer.choice, (texts) => texts.indexOf(longer.choice));
      if (hit) return take(hit, `brand set to '${hit.text}' (from '${longer.from}')`);
    }
    if (f.brand) await T.screenshot("menu-brand");
    // WO52 §1: Vinted offers 'Use "<text>" as brand' for a name its list lacks (live: 'Use "Relibeauty" as brand') —
    // our brand as written, before "List without brand" (never for a big brand: that is a failed search, the read-back
    // refuses it and the item waits)
    if (f.brand && !f.brand_big) {
      const custom = await find(f.brand, (texts) => texts.findIndex((t) => {
        const m = /^use\s+["“']?(.+?)["”']?\s+as\s+(?:a\s+)?brand$/i.exec(T.norm(t));
        return !!m && T.sameBrand(m[1], f.brand);
      }));
      if (custom) {
        await T.click(custom.row);
        T.picked(st, "brand", f.brand, f.brand);
        st.brandChoice = f.brand;
        st.guesses.push(`brand '${f.brand}' added as Vinted's own entry (its list has none)`);
        escape();
        return;
      }
    }
    const none = await noBrandOption();
    if (!none) {
      await T.screenshot("menu-no-brand");
      throw new Error("no 'List without brand' in Vinted's brand menu");
    }
    if (none.getAttribute("aria-checked") !== "true") await T.click(none);
    T.picked(st, "brand", f.brand || "", "List without brand");
    st.brandChoice = "";
    const offered = T.offered(seen).replace(/^ \(/, "; ").replace(/\)$/, "");
    st.guesses.push(f.brand ? `listed without a brand (Vinted has no '${f.brand}'${offered})` : "listed without a brand");
    escape();
  }

  // The first package size of ours this item's category offers. The sizes come from Vinted's server after the details
  // (live 2026-10-10, WO35: none drawn yet 4 ms after the price, twice — "package MEDIUM not offered ()"): waited for,
  // 10 s at most.
  // Vinted's own "Recommended" choice comes from its server a moment after the cells (and after the price): it is
  // applied over whatever is chosen then (live 2026-10-20: our Medium, clicked 43 ms after the price, read back as
  // Large — the badge on Large). So: the panel left to settle before the pick, and the pick watched for a moment
  // after — a size Vinted moved is chosen again, once (`st.notes` says so).
  async function packageSize(f, st = null) {
    await T.until(() => packageCells().length > 0, 10000);
    await T.quiet(300, 2500);
    const cells = packageCells();
    for (const code of f.package_sizes || []) {
      const cell = cells.find((c) => cellName(c) === PACKAGE[code]);
      if (!cell) continue;
      const radio = T.$(S().package.radio, cell);
      for (let round = 0; ; round++) {
        if (!(radio && radio.checked)) await T.click(cell);
        if (radio && !(await T.until(() => radio.checked, 3000))) {
          throw new Error(`the package size ${PACKAGE[code]} didn't take`);
        }
        await T.quiet(300, 1500);
        if (!radio || radio.checked) return;
        if (round >= 1) throw new Error(`the package size ${PACKAGE[code]} is moved to '${chosenPackage()}' by the page`);
        st?.notes.push(`the package size read '${chosenPackage()}' right after the pick (Vinted's own choice): `
                       + `${PACKAGE[code]} chosen again`);
      }
    }
    throw new Error(`package ${f.package_sizes} not offered (${cells.map(cellName).join(", ")})`);
  }

  // WO36 §4: before the form is reported, every field read back — a required one that isn't ours is chosen again
  // (once), an optional multi-select set to exactly our values (once; one it doesn't take is left out), the brand set
  // back when Vinted changed it. What still differs is the driver's diff: the listing waits, nothing is published.
  async function check(st, f) {
    const fixed = [];
    for (const [name, want] of [["size", f.size], ["condition", f.condition], ["skirt_length", f.skirt_length]]) {
      if (!want || !T.field(name, S()[name]?.selectors)) continue;
      const got = valuesOf(name)[0] || "";
      if (T.norm(got) !== T.norm(want) && !T.isReworded(st, name, want, got)) {   // WO52: the model's match is ours
        st.notes.push(`${name} read '${got}': chosen again`);
        await pick(st, name, want);
        fixed.push(name);
      }
    }
    for (const [name, list] of [["color", (f.colors || []).slice(0, 2)], ["material", (f.materials || []).slice(0, 3)]]) {
      if (!T.$(S()[name]?.selectors)) continue;
      const want = list.filter((v) => !(st.left[name] || []).includes(v));
      const got = valuesOf(name);
      const same = got.length === want.length && want.every((w) => got.some((g) => T.norm(g) === T.norm(w)));
      if (!same) {
        st.notes.push(`${name} read '${got.join(", ")}': set to '${want.join(", ")}'`);
        await setMulti(st, name, want);
        fixed.push(name);
      }
    }
    const shown = valueOf("brand");
    // WO51: Vinted pre-fills a brand of its own ("Disney" on a Relibeauty costume): the field must show OURS, or
    // Vinted's "List without brand" when we list none — an empty field or any other brand is set again
    const same = st.brandChoice ? T.sameBrand(shown, st.brandChoice) : noBrandRow(shown);
    if (st.brandChoice !== undefined && !same) {          // "List without brand" is what its field shows then (live)
      st.notes.push(`the brand read '${shown}': set again`);
      await brand(st, f);
      fixed.push("brand");
    }
    // the package is read back whatever else was fixed, once the panel has settled (live 2026-10-20: Vinted's late
    // "Recommended" had put Large over our Medium, and nothing else had needed a fix, so it was never looked at again)
    if ((f.package_sizes || []).length && packageCells().length) {
      await T.quiet(600, 3000);
      if (!(f.package_sizes || []).includes(chosenPackage())) {
        st.notes.push(`the package size read '${chosenPackage()}' at the check: chosen again`);
        await packageSize(f, st);
        fixed.push("package");
      }
    }
    await closeAll(st);
    return fixed.length ? `fixed: ${fixed.join(", ")}` : "as planned";
  }

  T.sites.vinted = {
    async fill(job, files, st) {
      const f = job.fields;
      await T.dismiss(S().promo_close.selectors);
      await T.step("photos", st, async () => {         // the file input is hidden (u-hidden): found, not "visible"
        const input = await T.need(S().photos.selectors, "photos", { visible: false });
        const n = Math.min(files.length, 20);
        const asked = T.watchRequests();                // Vinted's own upload calls, with their HTTP statuses
        st.attached = await T.attach(input, files.slice(0, 20), S().photos.drop);
        // The thumbnails — or Vinted's own "Sorry, something went wrong … system error" dialog over the photo area
        // (live 2026-10-20 08:00: 0 of 8 photos, the fill went on behind it and only the read-back caught it). The
        // dialog: a fresh page and the form filled again, twice at most, after a pause (background.js counts the
        // reloads: `job.reloads`); the last time, the step fails with the dialog's words and the upload calls seen.
        const dialog = () => T.$$(S().photos.error?.selectors || []).find(T.visible) || null;
        await T.until(() => (T.$$(S().photos.thumbs).length >= n || dialog() ? true : null), 60000);
        const shown = dialog();
        if (shown) {
          await T.screenshot("photos");
          const words = (shown.textContent || "").replace(/\s+/g, " ").trim().slice(0, 160);
          const calls = asked();
          const left = 2 - (job.reloads || 0);
          if (left > 0) {
            T.emit({ event: "progress", job_id: job.job_id,
                     what: `Vinted's system error during the photo upload ("${words.slice(0, 60)}") — a fresh page in `
                           + `${Math.round(T.photosRetryPauseMs / 1000)} s, ${left} ${left === 1 ? "try" : "tries"} left`
                           + (calls.length ? ` (its calls: ${calls.join(", ")})` : "") });
            await T.sleep(T.photosRetryPauseMs);
            T.reloadPage();                                                   // the job is handed to the new page
            await new Promise(() => {});                                      // this page is on its way out
          }
          throw new Error(`Vinted's system error during the photo upload: ${words}`
                          + (calls.length ? ` (its calls: ${calls.join(", ")})` : " (no upload call seen)"));
        }
        st.photosLoaded = await T.waitLoaded(S().photos.thumbs, n, 50000);
        if (st.photosLoaded < n) {                       // short: the missing ones attached once more, then counted
          const have = T.$$(S().photos.thumbs).length;
          st.notes.push(`photos: ${st.photosLoaded} of ${n} shown — the missing ${n - have} attached again`);
          await T.attach(input, files.slice(have, 20), S().photos.drop);
          await T.until(() => (T.$$(S().photos.thumbs).length >= n ? true : null), 30000);
          st.photosLoaded = await T.waitLoaded(S().photos.thumbs, n, 20000);
        }
        await T.screenshot("photos");
        if (st.photosLoaded < n) {
          const calls = asked();
          throw new Error(`${st.photosLoaded} of ${n} photos shown after a second attach`
                          + (calls.length ? ` (its calls: ${calls.join(", ")})` : " (no upload call seen)"));
        }
        return `${st.photosLoaded}/${n} shown`;
      }, { limit: 120000 });
      await T.step("title", st, async () => T.type(await T.need(S().title.selectors, "title"), job.copy.title));
      await T.step("description", st, async () =>
        T.type(await T.need(S().description.selectors, "description"), job.copy.description));
      // The tree, level by level; at every level the leaf by its id when it shows (a leaf row is a radio, a branch a
      // button: recorded 2026-10-06).
      await T.step("category", st, async () => walkCategory(st, f));
      // Vinted requires a brand (live 2026-10-09, WO35: the Solid & Striped set — Upload refused, "Fill in brand to
      // continue"). WO36 (the owner, 2026-10-12): our names in order (T.brandNames: the brand as shops list it, the
      // label's text, the alias file's names, the two parts of "MNG (Mango)"), each searched as written and in the other
      // spellings of the same name — never by a word of it; the name picked EXACTLY when Vinted lists it; else, once
      // every name was searched, the ONE brand that is a name of ours followed by more words ("alo" → "Alo Yoga"); else
      // Vinted's own "List without brand" (No brand indicated), the note listing what Vinted offered.
      await T.step("brand", st, async () => brand(st, f), { limit: 60000 });   // several names, each answered in turn
      if (f.size) await T.step("size", st, async () => pick(st, "size", f.size));
      await T.step("condition", st, async () => pick(st, "condition", f.condition));
      // colours and materials are optional on Vinted (its catalog): one it doesn't offer is left out (WO36 §3)
      for (const c of (f.colors || []).slice(0, 2)) {
        await T.step("color", st, async () => pick(st, "color", c, { optional: true }));
      }
      for (const m of (f.materials || []).slice(0, 3)) {
        await T.step("material", st, async () => pick(st, "material", m, { optional: true }));
      }
      if (f.skirt_length) await T.step("skirt_length", st, async () => pick(st, "skirt_length", f.skirt_length));
      await T.step("price", st, async () => T.type(await T.need(S().price.selectors, "price"), String(job.price)));
      await T.step("package", st, async () => packageSize(f, st));
      await T.dismiss(S().promo_close.selectors);
      await closeAll(st);
      await T.step("check", st, async () => check(st, f));   // WO36 §4: the form read back, fixed once
      st.photosLoadedEnd = await T.waitLoaded(S().photos.thumbs, Math.min(files.length, 20), 15000);
      await T.screenshot("photos-end");
      T.$(S().details_view?.selectors)?.scrollIntoView?.({ block: "start" });   // the form's screenshot: the details
      await T.sleep(500);
    },

    // WO43: the category chosen again (the leaf by its id down the new department's tree) and the size on the grid
    // that follows it, on the listing's edit page. Nothing else.
    async setFields(job, st) {
      const f = job.fields || {};
      // what the listing has now: a new category empties the condition and the package, and THOSE go back — the
      // owner's own choices (live 2026-10-18: the dry run had put our mapping's "Very good" / medium over her "Good" /
      // large); our values only where the page had none
      const before = { condition: valueOf("condition").trim(), package: chosenPackage(),
                       brand: valueOf("brand").trim() };
      st.notes.push(`before the change: brand ${before.brand || "none"}, condition ${before.condition || "none"}, `
                    + `package ${before.package || "none"}`);
      if (f.category_id) {
        await T.step("category", st, async () => walkCategory(st, f));
      }
      if (f.size) {
        await T.quiet(600, 4000);                        // the size grid follows the category
        await T.step("size", st, async () => pick(st, "size", f.size));
      }
      // live 2026-10-18: a new category empties the brand ("Fill in brand to continue" — Vinted refused the Save), the
      // condition and the package size — the listing's own set back, the same brand searched as the sell form does
      if (f.brand) {                                     // WO52 §0/§1: the brand itself changed (the owner's fix)
        await T.step("brand", st, async () => brand(st, { brand: f.brand, brand_candidates: f.brand_candidates || [f.brand],
                                                         brand_big: !!f.brand_big }), { limit: 60000 });
      } else if (before.brand && !valueOf("brand").trim()) {
        await T.step("brand", st, async () => brand(st, { brand: before.brand, brand_candidates: [before.brand] }),
                     { limit: 60000 });
      }
      const condition = before.condition || f.condition;
      const packages = [before.package, ...(f.package_sizes || [])].filter(Boolean);
      if (condition) await T.step("condition", st, async () => pick(st, "condition", condition));
      if (packages.length) await T.step("package", st, async () => packageSize({ package_sizes: packages }));
      await closeAll(st);
    },
    fieldsSeen(job, st) {
      const value = (sel) => (T.$(sel) ? T.fieldValue(T.$(sel)) : null);
      return { category: value(S().category.selectors), size: value(S().size?.selectors),
               condition: value(S().condition?.selectors), package: chosenPackage(),
               brand: value(S().brand?.selectors), picked: st.picked ? { ...st.picked } : null };
    },

    readBack(job, st) {
      const value = (name) => {                             // WO52 §2: the field a fallback found, else its selectors
        const el = T.field(name, S()[name]?.selectors);
        return el ? T.fieldValue(el) : null;                // WO51: what a field SHOWS (a <button> draws its choice)
      };
      const seen = {
        title: value("title"), description: value("description"),
        price: value("price"), photos: String(T.$$(S().photos.thumbs).length),
        photos_loaded: String(T.loaded(S().photos.thumbs)), package: chosenPackage(), ...st.picked,
      };
      // The form's own values (a multi-select's input lists its choices, comma-separated).
      const list = (name) => (value(name) || "").split(",").map((x) => x.trim()).filter(Boolean);
      const there = (name) => T.field(name, S()[name]?.selectors);
      for (const name of ["size", "condition", "skirt_length"]) if (there(name)) seen[name] = list(name).slice(0, 1);
      for (const name of ["color", "material"]) if (there(name)) seen[name] = list(name);
      if (there("brand")) seen.brand_shown = value("brand");
      seen.brand_choice = st.brandChoice ?? null;         // WO36: what the brand step picked ("" = without a brand)
      seen.left = st.left;                                 // WO36 §3: optional values the form didn't offer
      seen.reworded = st.reworded || {};                   // WO52 §2: an option in the site's new wording (the model's)
      // The category input shows the leaf's name: our path when it is that name, or when the leaf was clicked by its
      // own id and the field still shows what it showed then (Vinted renamed the leaf: still ours).
      const cat = value("category") || "";
      const leaf = String(job.fields.category_path || "").split(" > ").pop();
      const byId = st && typeof st.leafById === "string" && T.norm(cat) === T.norm(st.leafById);
      seen.category = cat ? [T.norm(cat) === T.norm(leaf) || byId ? job.fields.category_path : cat] : [];
      return seen;
    },

    submitButtons() {
      const re = S().submit.text ? new RegExp(S().submit.text, "i") : null;
      return T.$$(S().submit.selectors).filter((b) => T.visible(b) && (!re || re.test(T.norm(b.textContent))));
    },

    async submit(job, st) {
      const buttons = this.submitButtons();
      if (buttons.length !== 1) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "submit", page: "form",
                        message: `${buttons.length} Upload buttons: never a guess` });
      }
      // one last look at the package right before the click: Vinted's Recommended choice can land after the check
      // (live 2026-10-20) — a size it moved is chosen again, never published as Vinted's
      const sizes = (job.fields && job.fields.package_sizes) || [];
      const was = chosenPackage();
      if (sizes.length && packageCells().length && !sizes.includes(was)) {
        try {
          await packageSize({ package_sizes: sizes }, st);
          T.emit({ event: "progress", job_id: job.job_id,
                   what: `the package size had moved to '${was}' before the click: ${chosenPackage()} chosen again` });
        } catch (e) {
          return T.emit({ event: "error", job_id: job.job_id, stage: "submit", page: "form",
                          message: `the package size moved before the click and couldn't be set back: ${String(e && e.message ? e.message : e).slice(0, 200)}` });
        }
      }
      // WO71: Vinted's "Item must be unused" dialog still open over the form (it can come late): answered before the
      // click — Keep for an item that IS new without tags, else nothing published
      try {
        await answerUnused(st, (job.fields && job.fields.condition) || valueOf("condition"), 0);
      } catch (e) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "submit", page: "form",
                        message: String(e && e.message ? e.message : e).slice(0, 200) });
      }
      T.emit({ event: "step", job_id: job.job_id, name: "submit", ok: true, clicked: true });   // before: it navigates
      await T.click(buttons[0]);                                        // exactly once
    },

    async verify(job) {
      const text = (sel) => (T.$(sel)?.textContent || "").replace(/\s+/g, " ").trim();
      // the title's TEXT, not just its element: right after the page opens it can be there and still empty (live,
      // 2026-10-11: the first check of two live listings read "no title")
      await T.until(() => text(S().listing_title.selectors) || null, 10000);
      return { url: location.href, title: text(S().listing_title.selectors), price: text(S().listing_price.selectors),
               photos: T.$$(S().listing_photos.selectors).length, body: T.textOf().slice(0, 3000),
               first_photo: T.$(S().listing_photos.selectors)?.getAttribute("src") || null };   // WO37
    },

    // WO33, recorded from the first supervised publish (2026-10-08): Upload lands on the member page with an "Item
    // listed" dialog — "List another" [data-testid=list-promotion-submit-cta] and "Later"
    // [data-testid=list-promotion-cancel-cta]. Only Later is pressed (its id AND its text); List another and the page's
    // Bump buttons never are. No dialog within 6 s: nothing pressed.
    async landed(job, st) {
      const step = S().listed_later;
      const re = new RegExp(step.text, "i");
      const later = await T.until(() => T.$$(step.selectors).find((b) => T.visible(b) && re.test(T.norm(b.textContent))),
                                  6000);
      let did = "no Item listed dialog";
      if (later) {
        await T.click(later);
        const gone = await T.until(() => !later.isConnected || !T.visible(later), 4000);
        T.emit({ event: "step", job_id: job.job_id, name: "listed_later", ok: !!gone, clicked: true });
        did = gone ? "Item listed: Later" : "Item listed: Later pressed, the dialog still showing";
      }
      // WO35: the new listing by its address — Vinted's own JSON of the seller's newest items, the exact title.
      const member = (location.pathname.match(/\/member\/(\d+)/) || [])[1] || job.shop;
      const want = job.copy?.title;
      const end = Date.now() + 20000 * T.timeoutScale;
      while (member && want) {
        const items = await wardrobe(member);
        const mine = items.filter((x) => T.sameTitle(x.title, want));
        if (mine.length) return { url: mine[0].url, how: `${did}; the wardrobe's newest items`, listings: mine };
        if (Date.now() > end) break;
        await T.sleep(4000);
      }
      return did;
    },

    // WO52 follow-up (the owner, 2026-11-01: delete and post again with its brand — Vinted refuses the brand change on
    // a live listing): the listing page's Delete [data-testid=item-delete-button] (WO33, seen, never pressed before)
    // and the dialog it opens. `practice`: the dialog recorded, its Cancel pressed — never the delete. `remove`: the
    // button whose text is the one the practice recorded (job.confirm_text), pressed ONCE, then the dialog's end waited.
    async openDeleteDialog(job) {
      const button = await T.until(() => T.$$(S().delete_item?.selectors || ["[data-testid='item-delete-button']"])
        .find(T.visible), 15000);
      if (!button) {
        await T.screenshot("no-delete");
        T.emit({ event: "error", job_id: job.job_id, stage: "delete_item", page: "listing",
                 message: "no Delete button on the listing page" });
        return null;
      }
      await T.click(button);
      const dialog = await T.until(() => T.$$(["[role='dialog']", "[aria-modal='true']", "[data-testid*='modal' i]"])
        .find((d) => T.visible(d) && /delete/i.test(T.norm(d.textContent))), 8000);
      if (!dialog) {
        await T.screenshot("delete-no-dialog");
        T.emit({ event: "error", job_id: job.job_id, stage: "delete_dialog", page: "listing",
                 message: "Delete pressed, but no confirmation dialog showed" });
        return null;
      }
      return dialog;
    },

    async practice(job, st) {
      const dialog = await T.sites.vinted.openDeleteDialog(job);
      if (!dialog) return;
      const buttons = T.$$("button", dialog).filter(T.visible);
      const seen = { text: T.norm(dialog.textContent).slice(0, 300),
                     buttons: buttons.map((b) => T.norm(b.textContent || b.getAttribute("aria-label") || "")),
                     testids: buttons.map((b) => b.getAttribute("data-testid") || "") };
      await T.screenshot("delete-window");
      const cancel = buttons.find((b) => /^(cancel|no|keep|keep listing|go back|back|close)$/i.test(
        T.norm(b.textContent || b.getAttribute("aria-label") || "")));
      if (!cancel) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "delete_cancel", page: "listing",
                        message: `the dialog has no Cancel (${JSON.stringify(seen).slice(0, 300)})` });
      }
      await T.click(cancel);
      const closed = await T.until(() => !dialog.isConnected || !T.visible(dialog), 6000);
      await T.screenshot("after-cancel");
      T.emit({ event: "result", job_id: job.job_id, practice: true, window: seen, closed: !!closed, url: location.href });
    },

    async remove(job, st) {
      const want = T.norm(job.confirm_text || "");
      if (!want || /^(cancel|no|keep|back|close)/i.test(want)) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "delete_confirm", page: "listing",
                        message: "no confirm text recorded by a practice run" });
      }
      const dialog = await T.sites.vinted.openDeleteDialog(job);
      if (!dialog) return;
      const yes = T.$$("button", dialog).filter(T.visible).find((b) => T.norm(b.textContent || "") === want);
      if (!yes) {
        await T.screenshot("delete-window");
        return T.emit({ event: "error", job_id: job.job_id, stage: "delete_confirm", page: "listing",
                        message: `the dialog has no '${job.confirm_text}' button` });
      }
      T.emit({ event: "step", job_id: job.job_id, name: "delete_item", ok: true, clicked: true });
      await T.click(yes);
      await T.until(() => !dialog.isConnected || !T.visible(dialog), 15000);
      await T.screenshot("deleted");
      T.emit({ event: "result", job_id: job.job_id, delete_pressed: true, url: location.href });
    },

    async delist(job, st) {
      // The listing this agent created: its Hide, and the confirmation if one shows. Never Delete (WO32 §4).
      const re = new RegExp(S().hide.text, "i");
      const findHide = () => T.$$(S().hide.selectors).find((b) => T.visible(b) && re.test(T.norm(b.textContent)));
      if (job.restore) return this.restore(job, findHide);
      // WO40 (the UGG, 2026-10-16: "no Hide button" twice): the seller's buttons are drawn after the page script
      // starts — waited for, never read once. A Hide already pressed before a reload (job.pressed) is never pressed
      // again: its page only says whether it took.
      const unhide = () => T.$$("button").find((b) => T.visible(b) && /^unhide$/i.test(T.norm(b.textContent)));
      // Live 2026-11-27 1:15–1:19 AM (the Moncler snowsuit, sold on Depop): the listing's address answered Vinted's
      // "Page not found" (div[data-testid=page-not-found], h1) — deleted, or removed by Vinted — and three take-downs
      // failed "no Hide button"; thrift-api then asked the group to mark it sold there. That page is the listing GONE
      // already: nothing to hide, nothing pressed (selectors.json `gone_page`).
      const gonePage = () => T.$$(S().gone_page?.selectors || []).some(T.visible);
      const first = await T.until(() => findHide() || unhide() || (gonePage() ? "gone" : null), 15000);
      if (first === "gone" && !job.pressed) {
        await T.screenshot("gone");
        return T.emit({ event: "result", job_id: job.job_id, delisted: false, gone: true, url: location.href });
      }
      const hide = first === "gone" ? null : first;       // (after our own press: the paths below judge the page)
      if (hide && !findHide()) {
        await T.screenshot("delisted");
        return T.emit({ event: "result", job_id: job.job_id, delisted: true, hidden_already: true, url: location.href });
      }
      if (job.pressed) {
        await T.screenshot("delisted");
        if (hide) {
          return T.emit({ event: "error", job_id: job.job_id, stage: "hide", page: "listing",
                          message: "Hide pressed, the page reloaded, and it still offers Hide: not hidden" });
        }
        // Hidden only when it is still our listing's seller page (its Edit listing there) without Hide
        if (!T.$$("[data-testid='item-edit-button']").some((b) => T.visible(b))) {
          return T.emit({ event: "error", job_id: job.job_id, stage: "hide", page: "listing",
                          message: "Hide pressed, the page reloaded, and it isn't the listing's own page" });
        }
        return T.emit({ event: "result", job_id: job.job_id, delisted: true, url: location.href });
      }
      if (!hide) {
        await T.screenshot("no-hide");
        return T.emit({ event: "error", job_id: job.job_id, stage: "hide", page: "form", message: "no Hide button" });
      }
      T.emit({ event: "step", job_id: job.job_id, name: "hide", ok: true, clicked: true });
      await T.click(hide);
      const cre = new RegExp(S().confirm.text, "i");
      const confirm = await T.until(() => T.$$(S().confirm.selectors)
        .find((b) => T.visible(b) && cre.test(T.norm(b.textContent))), 4000);
      if (confirm) {
        await T.click(confirm);
        await T.until(() => !confirm.isConnected, 4000);
      }
      // WO33: hidden only when the Hide button has gone (the page then offers to show it again) — a confirmation we
      // don't recognise leaves it there: an error, tried again, never a false "done".
      const gone = await T.until(() => !T.$$(S().hide.selectors)
        .some((b) => b.isConnected && T.visible(b) && re.test(T.norm(b.textContent))), 8000);
      await T.screenshot("delisted");
      if (!gone) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "hide", page: "listing",
                        message: "Hide pressed, but the listing still offers Hide: not hidden" });
      }
      T.emit({ event: "result", job_id: job.job_id, delisted: true, url: location.href });
    },

    // 2026-11-11 (a cancelled sale relisted): our Hide undone — the same button, reading "Unhide" while the listing is
    // hidden, pressed ONCE; shown again when the page offers Hide. A listing not hidden is left (shown_already); a
    // press before a reload (job.pressed) is never pressed again: the page only says whether it took.
    async restore(job, findHide) {
      const findUnhide = () => [...T.$$(S().hide.selectors), ...T.$$("button")]
        .find((b) => T.visible(b) && /^unhide$/i.test(T.norm(b.textContent)));
      const first = await T.until(() => findHide() || findUnhide(), 15000);
      if (first && findHide() && !findUnhide()) {
        await T.screenshot("shown");
        return T.emit({ event: "result", job_id: job.job_id, restored: true, shown_already: !job.pressed,
                        url: location.href });
      }
      if (job.pressed) {
        await T.screenshot("shown");
        return T.emit({ event: "error", job_id: job.job_id, stage: "unhide", page: "listing",
                        message: "Unhide pressed, the page reloaded, and it still offers Unhide: still hidden" });
      }
      const unhide = findUnhide();
      if (!unhide) {
        await T.screenshot("no-unhide");
        return T.emit({ event: "error", job_id: job.job_id, stage: "unhide", page: "form", message: "no Unhide button" });
      }
      T.emit({ event: "step", job_id: job.job_id, name: "hide", ok: true, clicked: true });
      await T.click(unhide);
      const shown = await T.until(() => !!findHide() && !findUnhide(), 8000);
      await T.screenshot("shown");
      if (!shown) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "unhide", page: "listing",
                        message: "Unhide pressed, but the listing still offers Unhide: still hidden" });
      }
      T.emit({ event: "result", job_id: job.job_id, restored: true, url: location.href });
    },

    // WO33: the take-down control (Hide) looked for on our listing's page — never clicked; the page and its picture
    // are the evidence the selector is recorded from.
    async probe(job, st) {
      const re = new RegExp(S().hide.text, "i");
      const button = await T.until(() => T.$$(S().hide.selectors).find((b) => T.visible(b) && re.test(T.norm(b.textContent))),
                                   6000);
      await T.screenshot("probe");
      T.emit({ event: "result", job_id: job.job_id, probe: true, found: !!button, url: location.href,
               text: button ? button.textContent.replace(/\s+/g, " ").trim() : null });
    },

    // WO38: the sold orders from Vinted's own JSON (same origin, the page's cookies), read only — each order's
    // transaction id, title, price, date and status sentence; nothing about the buyer leaves the page.
    // WO72 (live 2026-11-22 → 29: that JSON answered 404 for a week): its addresses (selectors.json vinted.orders.json,
    // one or a list) tried in order; none answering → the "My orders" list as the page draws it (ordersDrawn), with
    // the JSON calls the page made while it was scrolled named in the note, so its new address can be recorded.
    async orders(job) {
      const conf = T.selectors.vinted.orders || {};
      const addresses = [].concat(conf.json || "/api/v2/my_orders?type=sold&status=all&page=1&per_page=20")
        .filter(Boolean);
      const tried = [];
      for (const first of addresses) {
        const got = await ordersJson(String(first));
        if (got.orders) return { source: "json", orders: got.orders, note: tried.length ? `JSON: ${tried.join("; ")}` : null };
        tried.push(got.why);
      }
      const drawn = await ordersDrawn(conf);
      if (!drawn.list && !drawn.rows.length) {
        throw new Error(`Vinted's sold orders answered ${tried.join("; ")} — and the page shows no order list`);
      }
      const calls = drawn.calls.length ? ` · its own calls while scrolled: ${drawn.calls.join(", ")}` : "";
      return { source: "page", orders: drawn.rows,
               note: `JSON ${tried.join("; ")} · the page's list: ${drawn.rows.length} orders in ${drawn.turns} scrolls`
                 + `${drawn.complete ? "" : " (not to its end)"}${calls}`.slice(0, 600) };
    },

    // WO72: ONE sale's status from Vinted's own data, read only — nothing pressed, sent, accepted, declined or marked.
    // Its transaction (/api/v2/transactions/<id>: the id the sale email named, or the one its conversation names):
    // its status words (Vinted's titles, kept only in order words: T.statusTexts) and their dates. A transaction is no
    // conversation: no chat is opened. The inbox LIST (its unread flags — reading the list marks nothing) is read
    // first; a sale whose own chat is unread is read again after, to prove the read marked nothing (`unread_kept`).
    // Without a transaction id: the conversations about the listing — only ones with no unread message are opened
    // (their JSON, for the transaction they name); an unread one is never opened (`unread`: the Mac says so to her).
    async saleStatus(job) {
      const sale = job.sale || {};
      const inbox = await inboxFlags(3);
      let tid = /^\d{5,}$/.test(String(sale.order_id || "")) ? String(sale.order_id) : null;
      let via = "transaction";
      let note = inbox.error ? `inbox: ${inbox.error}` : null;
      if (!tid) {
        const talk = await conversationOf(sale, inbox);
        if (talk.unread) {
          return { found: false, unread: true, maybe: !!talk.maybe, via: "chat",
                   note: "a conversation with an unread message may be this sale's: not opened" };
        }
        if (!talk.tid) return { found: false, via: "chat", note: talk.note || "no conversation names this listing" };
        tid = talk.tid;
        via = "chat";
      }
      if (sale.avoid_unread) {
        // a read once marked a message read (the Mac's flag, kv vinted_tx_marks_read): no transaction is read while an
        // unread chat came after the sale (which one is the sale's only its transaction would tell) — or unknown
        const since = Date.parse(sale.sold_at || "");
        const risky = !inbox.ok || [...inbox.flags.values()].some((f) => f.unread
          && !(Date.parse(f.updated_at || "") < since));
        if (risky) {
          return { found: false, unread: true, maybe: true, via,
                   note: "an unread chat came after the sale: its transaction isn't read" };
        }
      }
      const tx = await transactionOf(tid);
      if (tx.error) return { found: false, order_id: tid, via, error: tx.error };
      const thread = tx.thread != null ? String(tx.thread) : null;
      const unread = thread && inbox.ok ? inbox.flags.get(thread)?.unread === true : null;
      let kept = null;
      if (unread) {
        const after = await inboxFlags(3);
        kept = after.ok ? after.flags.get(thread)?.unread === true : null;
      }
      const words = T.statusTexts([tx.status_title, tx.shipment_title].filter(Boolean), 120);
      if (!words.length && (tx.status_title || tx.shipment_title)) note = `${note ? `${note} · ` : ""}its status words `
        + "weren't order words: not kept";
      return { found: true, order_id: tid, via, status_text: words.join(" / ").slice(0, 120) || null,
               codes: [tx.status, tx.shipment_status].filter((x) => x != null).map(String),
               updated_at: tx.updated_at, shipment_updated_at: tx.shipment_updated_at,
               unread: unread === null ? null : unread, unread_kept: kept, thread_known: thread != null, note };
    },

    // WO52 follow-up (the owner, 2026-11-01): the conversations about one of our listings — Vinted's offers happen in
    // conversations, so none means no offer either. Its inbox JSON (same origin) is read page by page and each entry
    // searched for the listing's id; only the COUNT leaves the page, never a buyer, a message or a name. null: the
    // inbox couldn't be read — never taken as "none".
    async conversationsAbout(id, photoKeys = []) {
      const mine = new Set((photoKeys || []).map(String));
      const byPhoto = (c) => (c.item_photos || []).some((p) => p && (mine.has(String(p.id))
        || mine.has(String(p.url || p.full_size_url || "").split("?")[0].split("/").pop())));
      const tpl = String(S().inbox?.url || "/api/v2/inbox?page={n}&per_page=50");
      const has = (o, depth = 0) => {
        if (o == null || depth > 6) return false;
        if (typeof o === "number" || typeof o === "string") return String(o) === String(id);
        if (Array.isArray(o)) return o.some((x) => has(x, depth + 1));
        if (typeof o === "object") return Object.values(o).some((x) => has(x, depth + 1));
        return false;
      };
      // WO71: also WHEN the listing's newest conversation was (its own updated_at) and in how many of them the last
      // word names an offer — the 30-day relist never deletes a listing a buyer is in the middle of. No names kept.
      let n = 0, read = 0, keys = null, latest = null, offers = 0;
      for (let page = 1; page <= 6; page++) {
        const r = await fetch(new URL(tpl.replace("{n}", String(page)), location.origin).href,
                              { credentials: "include", headers: { Accept: "application/json" } });
        if (!r.ok) return { count: null, read, error: `HTTP ${r.status}` };
        const data = await r.json();
        const list = data.conversations || data.inbox || data.items || [];
        if (!Array.isArray(list)) return { count: null, read, error: "no conversation list in the answer" };
        read += list.length;
        if (!keys && list[0] && typeof list[0] === "object") keys = Object.keys(list[0]).slice(0, 40);   // names only
        const hits = list.filter((c) => has(c) || (mine.size && byPhoto(c)));
        n += hits.length;
        for (const c of hits) {
          const at = c.updated_at ?? c.updated_at_ts ?? null;
          if (at != null && (latest == null || String(at) > String(latest))) latest = String(at);
          if (/\boffer/i.test(String(c.description || ""))) offers++;
        }
        if (list.length < 50) break;
      }
      return { count: n, read, keys, latest, offers };
    },

    async find(job, st) {
      // WO35: Vinted's own JSON of the seller's newest items (same origin, from the member page): each listing's exact
      // title and address — the confirmation after an upload. The tiles below only when the JSON can't be read.
      const member = (location.pathname.match(/\/member\/(\d+)/) || [])[1] || job.shop;
      if (Array.isArray(job.states)) {                  // WO56 §0.3: listings the bulk read lacked, by their own data
        const out = await statesOf(job, member);
        return T.emit({ event: "result", job_id: job.job_id, ...out, url: location.href });
      }
      if (job.all) {                                    // WO45 follow-up: every listing's price, state, photo count
        if (!member) return T.emit({ event: "error", job_id: job.job_id, stage: "find", page: "unknown",
                                     message: "no member page to read Vinted's data from" });
        try {
          const all = await wardrobeAll(member);
          return T.emit({ event: "result", job_id: job.job_id, listings: all.items, shape: all.shape,
                          source: "wardrobe", url: location.href, pages: all.pages, total: all.total,
                          complete: all.complete, note: all.note });
        } catch (e) {
          return T.emit({ event: "error", job_id: job.job_id, stage: "find", page: "unknown",
                          message: String(e && e.message ? e.message : e).slice(0, 200) });
        }
      }
      if (job.item_id && job.interest) {                // WO52 follow-up: likes, views and conversations, read only
        if (!member) return T.emit({ event: "error", job_id: job.job_id, stage: "find", page: "unknown",
                                     message: "no member page to read Vinted's data from" });
        try {
          const item = await wardrobeItem(member, job.item_id);
          // a listing whose photos can't be read can't be matched: its conversations are unknown, never "none"
          const talks = item && (item.photo_keys || []).length
            ? await T.sites.vinted.conversationsAbout(job.item_id, item.photo_keys)
            : { count: null, read: 0, error: "the listing's photos aren't in Vinted's data" };
          return T.emit({ event: "result", job_id: job.job_id, item, conversations: talks.count,
                          inbox_read: talks.read, inbox_error: talks.error || null, inbox_keys: talks.keys || null,
                          conversations_latest: talks.latest ?? null, conversation_offers: talks.offers ?? null,
                          url: location.href });
        } catch (e) {
          return T.emit({ event: "error", job_id: job.job_id, stage: "find", page: "unknown",
                          message: String(e && e.message ? e.message : e).slice(0, 200) });
        }
      }
      if (job.item_id) {                                // WO41: one listing's price and state, by its id
        if (!member) return T.emit({ event: "error", job_id: job.job_id, stage: "find", page: "unknown",
                                     message: "no member page to read Vinted's data from" });
        try {
          const item = await wardrobeItem(member, job.item_id);
          return T.emit({ event: "result", job_id: job.job_id, item, source: "wardrobe", url: location.href });
        } catch (e) {
          return T.emit({ event: "error", job_id: job.job_id, stage: "find", page: "unknown",
                          message: String(e && e.message ? e.message : e).slice(0, 200) });
        }
      }
      const items = member ? await wardrobe(member) : [];
      if (items.length) return T.emit({ event: "result", job_id: job.job_id, listings: items, source: "wardrobe",
                                        url: location.href });
      // The seller's own member page: its listings' addresses and titles, for the check after an interrupted upload.
      // The member page draws its tiles after it loads (a React app): wait for them, then for the grid to settle.
      await T.until(() => T.$$(S().shop_links.selectors).length > 0, 20000);
      await T.quiet(800, 5000);
      const listings = T.$$(S().shop_links.selectors).map((a) => ({
        url: a.href, text: (a.getAttribute("title") || a.textContent || "").replace(/\s+/g, " ").trim(),
      }));
      await T.screenshot("shop");
      T.emit({ event: "result", job_id: job.job_id, listings, url: location.href });
    },
  };
})();
