// Thrift crosslister (WO32): Depop's create-listing form — photos, the description (Depop has no title: its first line
// is the title), then Depop's own Downshift comboboxes, whose ids come from data/depop_catalog.json: group-input
// (category), variants-input (size), brand-input, condition-input, colour-input, source-input, age-input, style-input,
// attributes.<name>-input; each one's menu is <id without -input>-menu. Every combobox is cleared before typing (its
// menu filters by the typed text) and the option whose text IS the catalog value is picked. The category menu lists a
// name once per department ("Pants" under Women, Men, Kids): the one under the item's department is taken, never a
// guess. Then the price, Depop Shipping (the USPS radio) and its package size (the shippingMethods-input menu, recorded
// 2026-10-06). Boost ("Promote your item … Pay an extra 12% fee") is never turned on. Depop fills fields by itself once
// the photos are up (recorded: colour chips Cream + Grey, the brand, a package size): a multi-select keeps only our values
// (its other chips removed), a value already chosen is never clicked again (that would unselect it), and the form is read
// back from its own state — the inputs' values and the chips — not from what was clicked. Selectors: selectors.json →
// depop.
(function () {
  const T = globalThis.Thrift;
  const S = () => T.selectors.depop.steps;

  // WO38: Depop's sold list as drawn — one row per receipt (its link /sellinghub/sold-items/<id>/), the status word it
  // shows and when it sold ("20 days ago"); the row's other texts (the buyer's name) never leave the page. The status
  // sits beside the link, not in it (live 2026-10-14): the row is the nearest element holding the link and a status.
  const SOLD_WORD = /^(to ship|in transit|shipped|delivered|completed|canceled|cancelled|refunded)$/i;
  const receiptOf = (a) => ((a.getAttribute("href") || "").match(/\/sellinghub\/sold-items\/([^/?#]+)\/?/) || [])[1];
  const leavesOf = (el) => [...el.querySelectorAll("*")].filter((n) => !n.childElementCount)
    .map((n) => (n.textContent || "").trim()).filter(Boolean);
  const soldRows = () => {
    const out = [];
    const seen = new Set();
    for (const a of T.$$("a[href*='/sellinghub/sold-items/']")) {
      const id = receiptOf(a);
      if (!id || seen.has(id)) continue;
      seen.add(id);
      let row = a;                 // up to the element that holds this receipt's link and a status word, but no other's
      while (row.parentElement && row !== document.body && !leavesOf(row).some((t) => SOLD_WORD.test(t))) {
        const up = row.parentElement;
        if (T.$$("a[href*='/sellinghub/sold-items/']", up).some((x) => receiptOf(x) && receiptOf(x) !== id)) break;
        row = up;
      }
      const leaves = leavesOf(row);
      out.push({ order_id: id, status_text: leaves.find((t) => SOLD_WORD.test(t)) || null,
                 sold_ago: leaves.find((t) => /\bago$|^yesterday$|^just now$/i.test(t)) || null });
    }
    return out;
  };
  // Depop's receipts JSON in our fields (its shape, live 2026-10-14: {"objects": [{purchase_id — the id in the list's
  // /sellinghub/sold-items/<id>/ —, status "delivered_pending_feedback", sold_timestamp, items_amount, line_items[{
  // product_id}], parcels[{parcel_status "DELIVERED", shipped_at}], buyer, shipping_address, …}]}): the order's id,
  // its two status words, when it sold and shipped, the price, the product — never the buyer or the address.
  // the receipts list's raw entries (WO72's sale read picks one by its own receipt)
  const receiptsRaw = (data) => (Array.isArray(data) ? data : [data?.objects, data?.receipts, data?.data, data?.items]
    .find((x) => Array.isArray(x)) || []).filter((r) => r && typeof r === "object" && (r.purchase_id || r.id));
  const receiptsOf = (data) => {
    const list = Array.isArray(data) ? data : [data?.objects, data?.receipts, data?.data, data?.items]
      .find((x) => Array.isArray(x)) || [];
    return list.filter((r) => r && typeof r === "object" && (r.purchase_id || r.id)).map((r) => {
      const parcel = (Array.isArray(r.parcels) && r.parcels[0]) || {};
      const line = (Array.isArray(r.line_items) && r.line_items[0]) || {};
      const words = [r.status, parcel.parcel_status].filter((x) => typeof x === "string" && x);
      return { order_id: String(r.purchase_id || r.id), status_text: words.join(" / ").slice(0, 80) || null,
               sold_at: r.sold_timestamp || null, price: r.items_amount != null ? String(r.items_amount) : null,
               shipped_at: parcel.shipped_at || null,
               listing_id: line.product_id != null ? String(line.product_id) : null, title: null };
    });
  };
  // WO35: the SKUs a page shows (the seller's /manage/ page: "SKU: <our item id>") — our item ids anywhere in its text or
  // its inputs, so the driver can tell our listing by its SKU.
  const skusShown = () => {
    const ids = new Set();
    const body = document.body;
    const text = body ? `${body.innerText || ""}
${body.textContent || ""}` : "";   // jsdom: no innerText
    for (const m of text.matchAll(/\bi_\d{6}_[0-9a-f]{6}\b/g)) ids.add(m[0]);
    for (const el of document.querySelectorAll("input")) {
      for (const m of String(el.value || "").matchAll(/\bi_\d{6}_[0-9a-f]{6}\b/g)) ids.add(m[0]);
    }
    return [...ids];
  };
  // WO33: the listing's own state, from its JSON-LD (schema.org Product): sold out?
  const productLd = () => {
    try { return JSON.parse(T.$(S().listing_title.selectors)?.textContent || "null"); } catch (e) { return null; }
  };
  const soldOut = () => /SoldOut/i.test(String(productLd()?.offers?.availability || ""));
  // A button inside `root` whose text (or label) matches `pattern` exactly.
  const button = (root, pattern) => {
    const re = new RegExp(pattern, "i");
    return T.$$("button", root).find((b) => T.visible(b) && re.test(T.norm(b.textContent || b.getAttribute("aria-label") || "")));
  };
  // The bin next to Copy listing, then the "Delete listing" window (null, with an error emitted, when either is missing).
  const openDeleteWindow = async (job) => {
    const bin = await T.until(() => T.$$(S().delete_button.selectors).find(T.visible), 10000);
    if (!bin) {
      T.emit({ event: "error", job_id: job.job_id, stage: "delete_button", page: "listing", message: "no Delete listing bin on the page" });
      return null;
    }
    T.emit({ event: "step", job_id: job.job_id, name: "delete_bin", ok: true, clicked: true });
    await T.click(bin);
    const want = new RegExp(S().delete_dialog.text, "i");
    const dialog = await T.until(() => T.$$(S().delete_dialog.selectors).find((d) => T.visible(d) && want.test(T.norm(d.textContent))), 8000);
    if (!dialog) {
      await T.screenshot("no-delete-window");
      T.emit({ event: "error", job_id: job.job_id, stage: "delete_dialog", page: "listing", message: "the bin opened no Delete listing window" });
      return null;
    }
    return dialog;
  };
  // Is the listing still there? Its page fetched again (same site, the seller's cookies): its Product JSON-LD.
  const stillThere = async (url) => {
    try {
      const r = await fetch(url, { credentials: "include", cache: "no-store" });
      if (r.status === 404 || r.status === 410) return false;
      return /"@type"\s*:\s*"Product"/.test(await r.text());
    } catch (e) {
      return null;
    }
  };

  const menuOf = (cid) => document.getElementById(S().combo.menu.replace("{id}", cid.replace(/-input$/, "")))
    || document.getElementById(T.byId(cid)?.getAttribute("aria-controls") || "\u0000");   // WO52: a renamed id
  const optionsOf = (menu) => (menu ? [...menu.querySelectorAll(S().combo.options)].filter(T.visible) : []);
  const textOf = (el) => el.textContent.replace(/\s+/g, " ").trim();

  // The option whose text IS the value; a category path may show as its parts in that order (match_option, WO30).
  T.matchOption = (texts, value, category = false) => {
    const want = T.norm(value);
    let i = texts.findIndex((t) => T.norm(t) === want);
    if (i >= 0 || !category) return i;
    const parts = String(value).split(" > ").map(T.norm);
    return texts.findIndex((t) => {
      let n = T.norm(t), pos = 0;
      for (const p of parts) {
        const j = n.indexOf(p, pos);
        if (j < 0) return false;
        pos = j + p.length;
      }
      return true;
    });
  };

  const escape = (el) => el.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));

  async function options(cid, timeout = 8000) {
    return (await T.until(() => { const o = optionsOf(menuOf(cid)); return o.length ? o : null; }, timeout)) || [];
  }

  // A folded section (live 2026-11-27 12:12 AM, every Depop job and the form check: "source-input: not on the page"):
  // Depop moved Source, Age, Style and the attributes (Body fit, Type, Material, Occasion) into "Enhance your listing",
  // div#enhancements-content[hidden], opened by its own "Show All" button (aria-controls="enhancements-content",
  // aria-expanded="false"). An element hidden inside such a section: the section's own toggle (the control whose
  // aria-controls names it — selectors.json `folded`), only a plain disclosure button (T.disclosure).
  const foldOf = (el) => {
    for (let n = el && el.parentElement; n && n.nodeType === 1; n = n.parentElement) {
      if (!n.id || !(n.hidden || getComputedStyle(n).display === "none")) continue;
      const toggle = T.$$(S().folded?.selectors || ["[aria-controls]"]).find((b) =>
        !n.contains(b) && (b.getAttribute("aria-controls") || "").split(/\s+/).includes(n.id) && T.visible(b)
        && T.disclosure(b));
      if (toggle) return { section: n, toggle };
    }
    return null;
  };
  // Opened once with a real click (pressed again only if it didn't open: a second press would fold it back), then the
  // element waited for. True when it shows.
  async function unfold(el, st = null, timeout = 3000) {
    if (!el || T.visible(el)) return true;
    const fold = foldOf(el);
    if (!fold) return false;
    if (fold.toggle.getAttribute("aria-expanded") !== "true" || fold.section.hidden) {
      await T.click(fold.toggle);
      if (st) st.notes.push(`opened Depop's folded section '${T.labelOf(fold.toggle) || fold.section.id}'`);
    }
    return Boolean(await T.until(() => (T.visible(el) ? true : null), timeout));
  }

  // A combobox, once the form shows it (the size and the attributes come after the category: fast, they may not be
  // there yet — the live miss, WO32b), then a real click. One inside a folded section: the section opened first.
  async function open(cid, timeout = 5000) {
    let box = await T.until(() => {
      const b = T.byId(cid);
      return b && (T.visible(b) || foldOf(b)) ? b : null;
    }, timeout);
    if (box && !T.visible(box) && !(await unfold(box))) box = null;
    if (!box) box = await T.heal(cid);                  // WO52 §2: the field by its label, else by the model
    if (!box) throw new T.SiteChanged(`${cid}: not on the page`);
    await T.click(box);
    return box;
  }

  // The heading an option is listed under: its group's label, else the nearest text before it in the menu that is no
  // option ("Womenswear" above "Pants").
  T.headerOf = (opt, menu) => {
    const group = opt.closest("[role='group']");
    if (group && menu.contains(group)) {
      const by = group.getAttribute("aria-labelledby");
      const label = group.getAttribute("aria-label") || (by && T.byId(by)?.textContent);
      if (label && label.trim()) return label.trim();
    }
    let best = "";
    for (const el of menu.querySelectorAll("*")) {
      if (el.children.length || !el.textContent.trim() || el.closest("[role='option']")) continue;
      if (el.compareDocumentPosition(opt) & Node.DOCUMENT_POSITION_FOLLOWING) best = el.textContent.trim();
    }
    return best;
  };
  const DEPARTMENT = { women: /\bwom[ae]n/i, men: /\bmen/i, kids: /\bkid/i };
  // What the category field shows for our path "Women > Accessories > Bags": its leaf ("Bags", until 2026-11) or, since
  // Depop's 2026-11 form (live 2026-11-27, the canary's bag: "Women > Bags"), the department and the leaf.
  const catIs = (shown, path) => {
    const parts = String(path || "").split(" > ");
    const leaf = parts[parts.length - 1], n = T.norm(shown);
    return Boolean(n) && (n === T.norm(leaf) || n === T.norm(`${parts[0]} > ${leaf}`) || n === T.norm(path));
  };

  // A multi-select's chosen values: its chips, each with a "Remove <value>" button (recorded 2026-10-06).
  const chipButtons = (cid) => {
    const box = T.byId(cid);
    return box ? [...box.parentElement.querySelectorAll(S().combo.chip_remove)] : [];
  };
  const chipValue = (b) => (b.getAttribute("aria-label") || "").replace(/^remove\s+/i, "").trim();
  T.chipsOf = (cid) => chipButtons(cid).map(chipValue);
  const single = (cid) => {
    const ids = S().combo.ids;
    return [ids.category, ids.brand, ids.condition, ids.size, ids.package].includes(cid);
  };

  // WO45 follow-up: the shop's products from Depop's own JSON (its API host, with the page's sign-in token — the
  // receipts' way, WO38), each with its address, price, sold state and photo count when the data carries the pictures
  // (a list) — the bulk read behind the photo check, so no listing page is opened unless something looks wrong. The
  // first product's keys are reported once (`shape`).
  //
  // WO56 §0.3 (the Mac's events, 2026-10-20 → 11-09: every Depop bulk read was "source: page" with 25 listings — the
  // products JSON never answered, and the shop page's first screen of tiles was all that was read; ~80 older listings,
  // the Tory Burch loafers among them, were "not in bulk" for three weeks while live): the JSON's address is found
  // rather than assumed, and its pages are followed to the end.
  // - The address: the one the shop page itself fetched (its performance entries — what Depop's web app uses today),
  //   then ext/selectors.json's depop.shop_products.json (a list, "{shop}" the username, "{user_id}" the shop's
  //   number — read from the page's own data, else Depop's shop JSON). Each refusal is kept in `tried`; the first
  //   address that answers with a product list is the one (`base`, reported: the Mac logs it to be recorded).
  // - The pages: its own cursor (meta.cursor / next_cursor, else last_offset_id → offset_id, else meta.next) until
  //   meta.end, an empty page or no cursor (`complete`); a cursor seen before or a page with no new product ends it as a
  //   loop, PAGE_CAP pages or PAGE_BUDGET_MS at most (said in `note`).
  // WO56b (live 2026-11-10 7:18 AM: the shop page's own address, v3 by shop id, answered page 1 — 24 listings of ~110
  // — and refused page 2 with HTTP 400): first the selling hub's own list (selectors.json `shop_products.selling`: the
  // signed-in seller's listings for sale, 24 a page by `cursor` to meta.end — the requests Depop's selling-hub page
  // makes as it scrolls; the Thrift Chrome is signed in as the shop's owner), then the page's own address, then the
  // recorded ones. An address that doesn't reach its end (a next page refused, a page with nothing new) hands over to
  // the next one: the listings read so far are kept (each once), its path isn't asked again, its refusal is in `tried`
  // and `note` (what the page was asked with, the last page's meta keys, the refusal's words — never the token).
  // Returns {listings, …} — or {failed: true, tried} when no address answered (the scrolled tiles then).
  const PAGE_CAP = 120;                        // 120 pages of 24 (Depop's usual page): 2,880 listings
  const PAGE_BUDGET_MS = 120000;               // the whole read, inside the job's three minutes
  const PAGING = ["offset_id", "cursor", "after", "page", "offset"];
  const shopOf = (job) => job.shop || (location.pathname.match(/^\/([^/]+)\/?$/) || [])[1] || null;
  const productsIn = (data) => [data?.products, data?.objects, data?.items, data?.data, data?.results]
    .find(Array.isArray) || null;
  // The shop's own number: in the page's data (an object with its username and a numeric id), the addresses the page
  // fetched (/shop/<number>/), else Depop's shop JSON (/api/v1/shop/<username>/ → id).
  function userIdOnPage(shop) {
    const want = String(shop || "").toLowerCase();
    for (const e of (performance.getEntriesByType?.("resource") || [])) {
      const m = String(e.name || "").match(/webapi\.depop\.com\/(?:presentation\/)?api\/v\d+\/shop\/(\d+)\//);
      if (m) return m[1];
    }
    const walk = (x, depth) => {
      if (!x || typeof x !== "object" || depth > 12) return null;
      if (!Array.isArray(x) && String(x.username || "").toLowerCase() === want && /^\d+$/.test(String(x.id ?? ""))) {
        return String(x.id);
      }
      for (const v of Object.values(x)) {
        const found = walk(v, depth + 1);
        if (found) return found;
      }
      return null;
    };
    for (const s of T.$$(["script#__NEXT_DATA__", "script[type='application/json']"])) {
      let data = null;
      try { data = JSON.parse(s.textContent || "null"); } catch (e) { continue; }
      const id = walk(data, 0);
      if (id) return id;
    }
    return null;
  }
  async function userIdOf(shop, headers, tried) {
    const onPage = userIdOnPage(shop);
    if (onPage) return onPage;
    const url = `https://webapi.depop.com/api/v1/shop/${encodeURIComponent(shop)}/`;
    try {
      const r = await fetch(url, { credentials: "omit", headers });
      if (!r.ok) {
        tried.push(`shop JSON: HTTP ${r.status}`);
        return null;
      }
      const data = await r.json();
      const id = data?.id ?? data?.user?.id ?? data?.shop?.id;
      return /^\d+$/.test(String(id ?? "")) ? String(id) : (tried.push("shop JSON: no id in it"), null);
    } catch (e) {
      tried.push(`shop JSON: ${String(e && e.message ? e.message : e).slice(0, 60)}`);
      return null;
    }
  }
  const pathOf = (url) => { try { return new URL(url).pathname; } catch (e) { return String(url).slice(0, 80); } };
  // The address of the next page from a page's answer (null: the end).
  function nextPage(url, data) {
    const meta = data?.meta && typeof data.meta === "object" ? data.meta : {};
    if (meta.end === true || data?.end === true) return null;
    const u = new URL(url);
    const cursor = meta.cursor ?? meta.next_cursor ?? meta.nextCursor ?? data?.cursor ?? data?.next_cursor;
    if (cursor != null && cursor !== "" && cursor !== false) {
      u.searchParams.set("cursor", String(cursor));
      return u.href;
    }
    const offset = meta.last_offset_id ?? meta.next_offset_id ?? meta.offset_id;
    if (offset != null && offset !== "") {
      u.searchParams.set("offset_id", String(offset));
      return u.href;
    }
    const link = meta.next ?? data?.next;
    if (typeof link === "string" && link) return new URL(link, url).href;
    return null;
  }
  const productOf = (p) => {
    const slug = p.slug || (String(p.url || p.href || "").match(/\/products\/([^/?#]+)/) || [])[1] || null;
    const price = p.price?.priceAmount ?? p.price?.amount ?? p.priceAmount ?? p.price ?? null;
    const pics = Array.isArray(p.pictures) ? p.pictures.length : Array.isArray(p.photos) ? p.photos.length
      : Array.isArray(p.pictures_data) ? p.pictures_data.length : null;
    return { id: p.id != null ? String(p.id) : null, slug,
             price: price != null && typeof price !== "object" ? String(price) : null,
             sold: !!(p.sold || p.isSold || p.status === "SOLD"), photos: pics,
             // 2026-11-27: her hand edits are the item's own — the description (its first line is the title)
             ...(typeof p.description === "string" ? { description: p.description } : {}),
             // WO73: the first photo's address — her own listings compared with her Poshmark ones by the photo
             ...(firstPicture(p) ? { cover: firstPicture(p) } : {}),
             url: slug ? `${location.origin}/products/${slug}/` : null };
  };
  // the first picture's address, whatever shape Depop gives it: a string, {url}, {formats: {P0: {url}}}, a preview map
  // of sizes → addresses (the largest), or a nested object holding one
  const firstPicture = (p) => {
    const pics = Array.isArray(p.pictures) ? p.pictures : Array.isArray(p.photos) ? p.photos
      : Array.isArray(p.pictures_data) ? p.pictures_data : [];
    const urls = (v, depth = 0) => {
      if (typeof v === "string") return /^https?:\/\//.test(v) ? [v] : [];
      if (!v || typeof v !== "object" || depth > 3) return [];
      return Object.values(v).flatMap((x) => urls(x, depth + 1));
    };
    const found = urls(pics[0] ?? p.preview ?? null);
    return found.length ? found[found.length - 1] : null;
  };
  async function shopAll(job) {
    const token = (document.cookie.match(/(?:^|;\s*)access_token=([^;]+)/) || [])[1];
    const shop = shopOf(job);
    const tried = [];
    if (!shop) return { failed: true, tried: ["no shop name"] };
    const headers = { Accept: "application/json" };
    if (token) headers.Authorization = `Bearer ${decodeURIComponent(token)}`;
    const own = (performance.getEntriesByType?.("resource") || []).map((e) => String(e.name || ""))
      .find((n) => /webapi\.depop\.com\/(?:presentation\/)?api\/v\d+\/shop\/[^/]+\/(?:filteredProducts\/selling|products)\b/
        .test(n));
    const conf = T.selectors.depop.shop_products || {};
    const recorded = [].concat(conf.json || "https://webapi.depop.com/api/v2/shop/{shop}/products/?limit=200")
      .filter(Boolean).map(String);
    const templates = [];
    if (conf.selling) templates.push(String(conf.selling));    // WO56b: the selling hub's own list first
    if (own) {
      const u = new URL(own);
      for (const k of PAGING) u.searchParams.delete(k);
      templates.push(u.href);
    }
    templates.push(...recorded);
    let userId = null;                                // looked up only when a "{user_id}" address is reached
    const asked = new Set(), stuck = new Set();       // stuck: the paths that didn't reach their end — not asked again
    const t0 = Date.now();
    // WO56b: every address read adds to ONE list — each listing once, known by its id or its slug
    const listings = [], kept = new Set();
    const isNew = (rec) => !((rec.id && kept.has(`i:${rec.id}`)) || (rec.slug && kept.has(`s:${rec.slug}`)));
    const keep = (rec) => {
      if (rec.id) kept.add(`i:${rec.id}`);
      if (rec.slug) kept.add(`s:${rec.slug}`);
    };
    const notes = [];
    let pages = 0, shape = null, answered = null;
    const spent = () => pages >= PAGE_CAP || Date.now() - t0 > PAGE_BUDGET_MS * T.timeoutScale;
    for (const tpl of templates) {
      if (spent()) break;
      if (tpl.includes("{user_id}")) {
        if (userId === null) userId = (await userIdOf(shop, headers, tried)) || "";
        if (!userId) continue;
      }
      const base = tpl.replace("{shop}", encodeURIComponent(shop)).replace("{user_id}", userId || "");
      if (asked.has(base) || stuck.has(pathOf(base))) continue;
      asked.add(base);
      let first;
      try {
        const r = await fetch(base, { credentials: "omit", headers });
        if (!r.ok) {
          tried.push(`${pathOf(base)}: HTTP ${r.status}`);
          continue;
        }
        first = await r.json();
      } catch (e) {
        tried.push(`${pathOf(base)}: ${String(e && e.message ? e.message : e).slice(0, 60)}`);
        continue;
      }
      if (!productsIn(first)) {
        tried.push(`${pathOf(base)}: no product list in the answer`);
        continue;
      }
      // the address answers: every page of it
      answered = answered || pathOf(base);
      const mine = new Set(), cursors = new Set();     // this address's own: a page with nothing new to IT is a loop
      let data = first, url = base, n = 0, note = null;
      for (;;) {
        n++;
        pages++;
        const list = productsIn(data) || [];
        if (!shape && list[0] && typeof list[0] === "object") shape = Object.keys(list[0]).slice(0, 40);
        let fresh = 0;
        for (const p of list) {
          if (!p || typeof p !== "object") continue;
          const rec = productOf(p);
          const key = rec.id || rec.slug;
          if (!key || mine.has(key)) continue;
          mine.add(key);
          fresh++;
          if (isNew(rec)) {
            keep(rec);
            listings.push(rec);
          }
        }
        const next = list.length ? nextPage(url, data) : null;
        if (!next) {                                   // its end: the whole shop
          return { listings, shape, source: "json", pages, complete: true, base: pathOf(base), tried,
                   note: notes.length ? `${notes.join("; ")} — then read to its end from ${pathOf(base)}` : null };
        }
        if (!fresh || cursors.has(next)) {
          note = `page ${n} ${fresh ? "pointed back to a page read already" : "brought no product not seen before"} — `
            + "stopped there";
          break;
        }
        if (spent()) {
          note = `stopped after ${pages} pages (${listings.length} listings): the `
            + `${pages >= PAGE_CAP ? "page cap" : "time budget"}`;
          break;
        }
        cursors.add(next);
        if (pages % 5 === 0) {
          T.emit({ event: "progress", job_id: job.job_id, what: `products page ${pages} (${listings.length})` });
        }
        await T.sleep(250);                             // a breath between pages: about the pace of scrolling
        try {
          const r = await fetch(next, { credentials: "omit", headers });
          if (!r.ok) {
            // WO56b (live 2026-11-10 7:18 AM: v3 by shop id answered page 1, refused page 2 with 400): what the next
            // page was asked with (its parameters' names), what the last page's meta held (its keys) and what the
            // refusal said — the paging to record. Never a header (the token) nor a value that looks like one.
            let said = "";
            try { said = (await r.text()).replace(/\s+/g, " ").replace(/[A-Za-z0-9._~+/=-]{24,}/g, "…").slice(0, 120); }
            catch (e) { /* no body */ }
            const keys = [...new URL(next).searchParams.keys()].join(",") || "none";
            const meta = data?.meta && typeof data.meta === "object" ? Object.keys(data.meta).join(",") : "";
            note = `page ${n + 1} answered HTTP ${r.status} — ${listings.length} listings read (asked with: ${keys}; `
              + `page ${n}'s meta: ${meta || "none"}; it said: ${said || "nothing"})`;
            break;
          }
          data = await r.json();
          url = next;
        } catch (e) {
          note = `page ${n + 1}: ${String(e && e.message ? e.message : e).slice(0, 60)} — ${listings.length} read`;
          break;
        }
      }
      // WO56b: not to its end — the next address carries on, with what this one read
      stuck.add(pathOf(base));
      notes.push(`${pathOf(base)} ${note}`);
      tried.push(`${pathOf(base)}: ${note}`);
    }
    if (answered) {
      return { listings, shape, source: "json", note: notes.join("; ") || null, pages, complete: false,
               base: answered, tried };
    }
    return { failed: true, tried };
  }

  // WO56 §0.3: the shop page's tiles, ALL of them — Depop draws more as the page scrolls: the last tile scrolled into
  // view and the page to its foot until three turns bring no new tile (`complete`), TILE_TURNS or TILE_BUDGET_MS at
  // most. Only scrolling: nothing on the page is clicked.
  const TILE_TURNS = 80;
  const TILE_BUDGET_MS = 90000;
  async function allTiles() {
    const hrefs = () => new Set(T.$$(S().shop_links.selectors).map((a) => a.getAttribute("href")).filter(Boolean));
    let have = hrefs().size, still = 0, turns = 0;
    const end = Date.now() + TILE_BUDGET_MS * T.timeoutScale;
    while (still < 3 && turns < TILE_TURNS && Date.now() < end) {
      turns++;
      const tiles = T.$$(S().shop_links.selectors);
      try { tiles.at(-1)?.scrollIntoView?.({ block: "end" }); } catch (e) { /* a detached tile */ }
      try { window.scrollTo(0, document.documentElement.scrollHeight || document.body.scrollHeight); } catch (e) { /* */ }
      window.dispatchEvent(new Event("scroll"));
      await T.until(() => hrefs().size > have || null, 3000);
      const now = hrefs().size;
      if (now > have) {
        have = now;
        still = 0;
      } else {
        still++;
      }
    }
    return { complete: still >= 3, turns };
  }

  // WO56 §0.3: ONE listing's own state from its own page — never from its absence in the shop's data: fetched (the
  // seller's cookies, no tab opened), a 404 / 410 → "gone" (Depop's "Sorry, that page doesn't exist"); its schema.org
  // Product (the JSON-LD the listing check reads) → "sold" (SoldOut) or "live", with its photo count and price; any
  // other answer (a challenge page, no product data) → "unknown", never gone.
  const politely = (ms) => new Promise((resolve) => setTimeout(resolve, ms * T.timeoutScale));
  const productLdIn = (html) => {
    let doc;
    try { doc = new DOMParser().parseFromString(html, "text/html"); } catch (e) { return null; }
    const scripts = [...T.$$(S().listing_title.selectors, doc), ...doc.querySelectorAll("script[type='application/ld+json']")];
    for (const s of scripts) {
      let data = null;
      try { data = JSON.parse(s.textContent || "null"); } catch (e) { continue; }
      for (const x of [data, ...(Array.isArray(data) ? data : []), ...(Array.isArray(data?.["@graph"]) ? data["@graph"] : [])]) {
        if (x && typeof x === "object" && !Array.isArray(x) && /\bProduct\b/.test(String(x["@type"] || ""))) return x;
      }
    }
    return null;
  };
  async function productState(slug) {
    let r;
    try {
      r = await fetch(`${location.origin}/products/${encodeURIComponent(slug)}/`,
                      { credentials: "include", cache: "no-store", headers: { Accept: "text/html" } });
    } catch (e) {
      return { state: "unknown", detail: String(e && e.message ? e.message : e).slice(0, 80) };
    }
    if (r.status === 404 || r.status === 410) return { state: "gone", http: r.status, how: "its Depop page" };
    if (!r.ok) return { state: "unknown", http: r.status };
    const ld = productLdIn(await r.text());
    if (!ld) return { state: "unknown", http: r.status, detail: "no product data on its page" };
    const offers = Array.isArray(ld.offers) ? ld.offers[0] || {} : ld.offers || {};
    const sold = /SoldOut/i.test(String(offers.availability || ""));
    const photos = Array.isArray(ld.image) ? ld.image.length : null;
    return { state: sold ? "sold" : "live", http: r.status, how: "its Depop page", photos,
             price: offers.price != null ? String(offers.price) : null };
  }

  // WO56 §0.3: the listings the bulk read lacked, each by its own page, in ONE job on the shop page. A listing known
  // live is read first (`job.control`, else the shop page's first tile): a 404 is believed only when that one answers
  // 200 — a wrong address would answer 404 for every listing.
  async function statesOf(job) {
    let control = job.control && job.control.key ? job.control : null;
    if (!control) {
      const href = T.$$(S().shop_links.selectors).map((a) => a.getAttribute("href") || "")
        .find((h) => /\/products\/[^/]+/.test(h));
      const slug = href ? (href.match(/\/products\/([^/?#]+)/) || [])[1] : null;
      if (slug) control = { key: slug, url: `${location.origin}/products/${slug}/` };
    }
    const checked = control ? await productState(control.key) : { state: "unknown", detail: "no listing known live" };
    const trusted = checked.http === 200;
    const states = {};
    const want = (job.states || []).filter((x) => x && x.key);
    for (const [i, x] of want.entries()) {
      if (i) await politely(400);                     // one page at a time, a breath between (a person's pace)
      let st = await productState(x.key);
      if (st.state === "gone" && !trusted) {
        st = { ...st, state: "unknown", detail: `${st.http}, but the listing known live (${control?.key || "none"}) `
          + `didn't answer either (${checked.http || checked.detail || checked.state})` };
      }
      states[x.key] = st;
      if (i % 10 === 9) T.emit({ event: "progress", job_id: job.job_id, what: `own pages: ${i + 1} of ${want.length}` });
    }
    return { states, control: control ? { ...control, ...checked } : null, trusted, source: "own" };
  }

  // WO45 (live 2026-10-17/18, the Polo tee, three times): Depop's package menu for this seller offered Medium, Large
  // and Extra large only, and our "Extra small" failed the form each time. A package size the menu doesn't offer is
  // the smallest offered one that is at least ours, else the largest offered — said in the "check:" line; the choice
  // is kept (st.packageChoice) so the tidy sets THAT back, not the one the menu lacks.
  const PACKAGE_ORDER = ["extra small", "small", "medium", "large", "extra large"];
  const packageRank = (t) => PACKAGE_ORDER.findIndex((p) => T.norm(t).startsWith(T.norm(p)));
  // 2026-10-22 (the owner, after the dress i_261021_93bd13 — the third listing the package race stopped in five days:
  // the Polo tee, the leggings, the dress): Depop suggests a package size by itself once the photos are up and again
  // after any change to the chips or the brand, and its choice can land after ANY look of ours — a timed set-back
  // can't win that. So the rule, not the timing: Depop's own choice is KEPT when it is at least ours (its shipping
  // estimate for the item; a maxi dress isn't under 8 oz), ours goes in only when the field is empty or Depop's is
  // smaller, and a size the form shows is never a failure (the driver takes any of Depop's five; one still below the
  // plan at the click is said in the notes — never a cancelled listing).
  const packageBelow = (shown, want) => packageRank(shown) < packageRank(want);     // empty or unknown: below
  async function packageAtLeast(st, cid, want, when) {
    const current = (T.byId(cid)?.value || "").trim();
    if (current && !packageBelow(current, want)) {
      if (packageRank(current) > packageRank(want) && !st.packageKept) {
        st.packageKept = current;
        st.notes.push(`package: Depop's '${current}' kept (ours would be ${want})`);
      }
      T.picked(st, cid, want, current);
      return "kept";
    }
    if (current) st.notes.push(`Depop's package size '${current}' ${when} is below ours: ${want} chosen`);
    await packageSize(st, cid, want);
    return "set";
  }
  async function packageSize(st, cid, want) {
    try {
      await choose(st, cid, want, { prefix: true });
      st.packageChoice = want;
      return;
    } catch (e) {
      if (!/no option/.test(String(e && e.message))) throw e;
    }
    const box = await open(cid);
    await T.type(box, "");
    const all = await options(cid, 3000);
    const texts = all.map(textOf);
    const ranked = all.map((o, k) => ({ o, t: texts[k], r: packageRank(texts[k]) })).filter((x) => x.r >= 0);
    const mine = packageRank(want);
    const bigger = ranked.filter((x) => x.r >= mine).sort((a, b) => a.r - b.r);
    const pick = bigger[0] || ranked.sort((a, b) => b.r - a.r)[0];
    if (!pick) {
      escape(box);
      throw new Error(`${cid}: no option '${want}' (offered: ${texts.slice(0, 8).join(", ")})`);
    }
    await T.click(pick.o);
    await T.until(() => !optionsOf(menuOf(cid)).length, 1500);
    // the choice as the FORM shows it (the option's text carries its sub-line, "MediumUnder 1lb" — live 2026-10-18,
    // the second mismatch): the input's value once the menu closed, else the option's first line
    const shown = (T.byId(cid)?.value || "").trim() || String(pick.t).split(/\n|Under/)[0].trim();
    T.picked(st, cid, want, shown);
    st.packageChoice = shown;
    st.guesses.push(`package size set to '${shown}' (Depop offers no '${want}': ${texts.map((t) => t.split(/\n|Under/)[0].trim()).join(", ")})`);
  }

  async function choose(st, cid, value, { typed = null, category = false, optional = false, prefix = false } = {}) {
    if (optional && !(await T.until(() => T.byId(cid), 1500))) {
      st.notes.push(`${cid}: not on this form, left out`);
      return;
    }
    if (!single(cid) && T.chipsOf(cid).some((c) => T.norm(c) === T.norm(value))) {
      T.picked(st, cid, value, value);                   // chosen already (Depop's own suggestion): never clicked again
      return;
    }
    const current = T.byId(cid)?.value || "";
    if (single(cid) && !category && current &&            // a single choice already ours (live 2026-10-11: Depop had
        (prefix ? T.norm(current).startsWith(T.norm(value)) : T.norm(current) === T.norm(value))) {   // put "Small" in,
      T.picked(st, cid, value, current);                  // and its menu answered "No option" to "Small" typed again)
      return;
    }
    const box = await open(cid);
    await T.type(box, typed ?? value);                    // T.type clears the field first
    // The menu filters by the typed text: wait until it offers what we want (an older list may still be showing),
    // else take what it shows after 4 s.
    const leaf = T.norm(String(value).split(" > ").pop());
    const want = (texts) => (prefix ? texts.some((t) => T.norm(t).startsWith(T.norm(value)))
      : T.matchOption(texts, value, category) >= 0 || (category && texts.some((t) => T.norm(t) === leaf)));
    if (!(await T.until(() => want(optionsOf(menuOf(cid)).map(textOf)), 4000)) && category) {
      // WO51 (live 2026-11-01, the Topten vest): Depop's menu still showed its unfiltered list (T-shirts, Jerseys …)
      // 4 s after "Vests" was typed, and filtered a moment later — typed once more and waited for longer
      st.notes.push(`${cid}: the menu hadn't filtered for '${typed ?? value}' — typed again`);
      await T.type(box, typed ?? value);
      await T.until(() => want(optionsOf(menuOf(cid)).map(textOf)), 8000);
    }
    const opts = await options(cid);
    const texts = opts.map(textOf);
    let i = prefix ? texts.findIndex((t) => T.norm(t).startsWith(T.norm(value))) : T.matchOption(texts, value, category);
    let offered = texts;
    if (i < 0 && !category && !texts.length) {           // a menu that offers nothing for the typed text: its whole
      await T.type(box, "");                             // list, our value picked from it
      const all = await options(cid, 3000);
      const allTexts = all.map(textOf);
      offered = allTexts;                                // WO45 (live 2026-10-18: "offered: " came out empty)
      st.offered = { ...(st.offered || {}), [cid]: allTexts };
      const k = prefix ? allTexts.findIndex((t) => T.norm(t).startsWith(T.norm(value))) : T.matchOption(allTexts, value, false);
      if (k >= 0) {
        await T.click(all[k]);
        T.picked(st, cid, value, allTexts[k]);
        if (single(cid)) await T.until(() => !optionsOf(menuOf(cid)).length, 1500);
        return;
      }
    }
    let shown = texts[i];
    if (i < 0 && category) {                             // the leaf's name, under the item's department heading
      const [dept, , name] = String(value).split(" > ");
      const menu = menuOf(cid);
      const cands = opts.map((o, k) => ({ k, t: texts[k], h: T.headerOf(o, menu) }))
        .filter((c) => T.norm(c.t) === T.norm(name));
      let mine = cands.filter((c) => DEPARTMENT[T.norm(dept)]?.test(c.h));
      // WO51 (live 2026-11-01, the Topten vest): "Vests" sits under Women › Coats and jackets AND Women › Suits — the
      // heading that is our path's own ("Women > Coats and jackets") decides between them
      const head = String(value).split(" > ").slice(0, -1).join(" > ");
      if (mine.length > 1 && head) {
        const exact = mine.filter((c) => T.norm(c.h || "") === T.norm(head));
        if (exact.length) mine = exact;
      }
      st.notes.push(`category menu: ${cands.map((c) => `${c.h || "?"} › ${c.t}`).join(", ") || "nothing named " + name}`);
      if (mine.length === 1) {
        i = mine[0].k;
        shown = `${mine[0].h} › ${mine[0].t}`;
      }
      if (i < 0 && head) {
        // WO52 §1 (the owner: "never leave it unposted — pick the closest category logically"): our leaf isn't under
        // our heading here — the heading's own "Other" (the family's Other), typed and picked, said in a check line
        await T.type(box, "Other");
        await T.until(() => optionsOf(menuOf(cid)).some((o) => T.norm(textOf(o)) === "other"), 4000);
        const all = await options(cid);
        const k = all.findIndex((o) => T.norm(textOf(o)) === "other" && T.norm(T.headerOf(o, menuOf(cid)) || "") === T.norm(head));
        if (k >= 0) {
          await T.click(all[k]);
          T.picked(st, cid, value, `${head} › Other`);
          st.categoryFallback = `${head} > Other`;
          st.guesses.push(`Depop: category set to ${head} › Other (closest: Depop had no '${name}' there)`);
          await T.until(() => !optionsOf(menuOf(cid)).length, 1500);
          return;
        }
      }
    }
    if (i < 0 && !category && opts.length) {           // WO52 §2: the site's new wording for our value, by the model
      const k = await T.aiOption(st, cid, value, opts);
      if (k >= 0) {
        i = k;
        shown = texts[k];
      }
    }
    if (i < 0) {
      await T.screenshot(`menu-${cid}`);                // the open menu, for the record
      escape(box);
      if (optional) {                                    // WO36: an optional field without our value stays empty —
        T.setValue(box, "");                             // never the first option, never a near one
        leftOut(st, cid, value, `no option '${value}'${T.offered(offered, 8)}`);
        return;
      }
      throw new Error(`${cid}: no option '${value}' (offered: ${offered.slice(0, 8).join(", ")})`);
    }
    await T.click(opts[i]);
    T.picked(st, cid, value, shown);
    if (single(cid)) await T.until(() => !optionsOf(menuOf(cid)).length, 1500);       // its menu closes
    else if (!(await T.until(() => T.chipsOf(cid).some((c) => T.norm(c) === T.norm(value)), 1500))) {   // its chip
      // WO51 (live 2026-11-01, the Parke set): Depop's own two colours were in, so "White" never became a chip and
      // stayed typed in the box — the text is cleared; the tidy makes room and adds it back
      clearTyped(cid);
      st.notes.push(`${cid}: '${value}' didn't take (chips: ${T.chipsOf(cid).join(", ") || "none"}) — typed text cleared`);
    }
    clearTyped(cid);
  }

  // WO51: a multi-select's own text box holds no leftover text (a pick that didn't take, a menu closed mid-typing)
  const clearTyped = (cid) => {
    const box = T.byId(cid);
    if (box && !single(cid) && T.typeable(box) && (box.value || "").trim()) {
      T.setValue(box, "");
      box.dispatchEvent(new Event("change", { bubbles: true }));
    }
  };
  T.typedLeft = () => [...document.querySelectorAll("form input[role='combobox']")]
    .filter((b) => b.id && !single(b.id) && (b.value || "").trim()).map((b) => `${b.id}: ${b.value.trim()}`);

  // WO36 §3: an optional value the form doesn't offer is left out — said in the notes, and the read-back expects it
  // absent (st.left, which the driver takes off its plan).
  const leftOut = (st, cid, value, why) => {
    (st.left[cid] = st.left[cid] || []).push(value);
    st.notes.push(`${cid}: ${why} — left empty`);
  };

  // The size menu lags after a category change (the catalog's known gaps), and a menu opened during the lag keeps its
  // old list: read it until it shows the size, opening it again every 0.8 s, 12 s at most.
  async function size(st, value) {
    const cid = S().combo.ids.size;
    const end = Date.now() + 12000 * T.timeoutScale;
    let texts = [];
    for (;;) {
      const box = await open(cid);
      T.setValue(box, "");
      const shown = await T.until(() => {
        texts = optionsOf(menuOf(cid)).map(textOf);
        return T.matchOption(texts, value) >= 0;
      }, 800);
      escape(box);
      if (shown || Date.now() > end) break;
    }
    st.sizeMenu = texts.slice(0, 60);
    await choose(st, cid, value);
  }

  // Depop's brand menu answers the typed text from its server: read it until our brand (or its clean form) is offered,
  // 8 seconds at most. None → the field cleared (its clear button), never a nearby brand left selected.
  // Its search matches the typed text as written ("J. Crew" finds only "Other", "J.Crew" finds J.Crew: recorded
  // 2026-10-06), so the spellings are tried in turn: ours, without the space after a dot, without punctuation.
  T.brandSpellings = (value, typed) => [...new Set([typed, value, String(value).replace(/\.\s+/g, "."),
                                                    String(value).replace(/[^A-Za-z0-9& ]+/g, "").replace(/\s+/g, " ")]
                                                   .filter(Boolean))];

  // WO36 (the owner, 2026-10-12 — the Alo set: "Alo" typed found no "Alo" and Depop's own right "Alo Yoga" was replaced
  // by "Other"): our names in order (T.brandNames: the brand as shops list it, the label's text, the alias file's names,
  // the two parts of "MNG (Mango)"), each searched as written and in the other spellings of the same name; the name
  // picked EXACTLY when Depop offers it; else, once every name was searched, the ONE option that is a name of ours
  // followed by more words ("alo" → "Alo Yoga"); else Depop's "Other" (it requires a brand), the note listing what
  // Depop offered. Depop's own fill-in (it puts a brand in once the photos are up) is kept when it IS one of our names.
  async function brand(st, value, typed, names = [value]) {
    const cid = S().combo.ids.brand;
    const box = T.byId(cid);
    const theirs = box && box.value;
    const own = theirs ? T.brandChoose(names, [theirs]) : { choice: null };
    if (own.choice && own.how === "exact") {             // Depop filled one of our names in by itself
      T.picked(st, cid, value, theirs);
      st.brandChoice = theirs;
      const note = T.brandNote(value, theirs);
      if (note) st.guesses.push(note);
      return;
    }
    const seen = [];                                     // every brand Depop offered for our names
    for (const name of names) {
      for (const spelling of T.brandSpellings(name, name === value ? typed : name)) {
        const hit = await brandSearch(cid, box, spelling, (texts) => texts.findIndex((t) => T.sameBrand(t, name)), seen);
        if (hit) {
          await T.click(hit.option);
          T.picked(st, cid, value, hit.text);
          st.brandChoice = hit.text;
          const note = T.brandNote(value, hit.text);
          if (note) st.guesses.push(note);
          return;
        }
      }
    }
    const longer = T.brandChoose(names, seen);           // no exact name: the ONE longer one ("alo" → "Alo Yoga")
    if (longer.choice) {
      const hit = await brandSearch(cid, box, longer.choice, (texts) => texts.indexOf(longer.choice), []);
      if (hit) {
        await T.click(hit.option);
        T.picked(st, cid, value, hit.text);
        st.brandChoice = hit.text;
        st.guesses.push(`brand set to '${hit.text}' (from '${longer.from}')`);
        return;
      }
    }
    await T.screenshot(`menu-${cid}`);
    await brandOther(st, value, seen);
  }

  // One search of Depop's brand menu (its server answers the typed text a moment later): the option `find` points at,
  // as soon as it shows; null after 5 s, or once the menu has offered only "Other" for 1.2 s (Depop has nothing under
  // this spelling). What it offered is added to `seen`.
  async function brandSearch(cid, box, text, find, seen) {
    await open(cid);
    await T.type(box, text);
    let opts = [], texts = [], since = performance.now(), last = "";
    const found = await T.until(() => {
      opts = optionsOf(menuOf(cid));
      texts = opts.map(textOf);
      const i = find(texts);
      if (i >= 0) return { option: opts[i], text: texts[i] };
      const now = texts.join("|");
      if (now !== last) { last = now; since = performance.now(); }
      if (texts.length === 1 && T.norm(texts[0]) === "other" && performance.now() - since > 1200) return { none: true };
      return null;
    }, 5000);
    for (const t of texts) if (T.norm(t) !== "other" && !seen.includes(t)) seen.push(t);
    return found && found.option ? found : null;
  }

  // Depop requires a brand (live 2026-10-09, WO35: the silk pants have none — Post was refused, "This field is
  // required" under Brand, and the form stayed). An item with no brand, or one Depop doesn't list, gets Depop's own
  // "Other": typed, and the option that reads exactly "Other" clicked.
  async function brandOther(st, value, seen = []) {
    const cid = S().combo.ids.brand;
    const box = await open(cid);
    await T.type(box, "Other");
    let opts = [], texts = [];
    const other = await T.until(() => {
      opts = optionsOf(menuOf(cid));
      texts = opts.map(textOf);
      const i = texts.findIndex((t) => T.norm(t) === "other");
      return i >= 0 ? opts[i] : null;
    }, 5000);
    if (!other) {
      await T.screenshot(`menu-${cid}-other`);
      await clearBrand(box);
      throw new Error(`no 'Other' in Depop's brand menu (offered: ${texts.slice(0, 6).join(", ")})`);
    }
    await T.click(other);
    st.brandOther = true;
    T.picked(st, cid, value || "Other", "Other");
    st.brandChoice = "Other";
    st.guesses.push(value ? `brand set to 'Other' (Depop has no '${value}'${T.offered(seen).replace(/^ \(/, "; ").replace(/\)$/, "")})`
      : "brand set to 'Other' (no brand)");
  }

  async function clearBrand(box) {
    T.setValue(box, "");
    escape(box);
    const clear = T.$(S().brand_clear.selectors);
    if (clear && T.visible(clear)) await T.click(clear);
  }

  // What each multi-select should hold, from the job (every multi-select on the form: none unless planned).
  const planned = (f) => {
    const ids = S().combo.ids;
    const out = {};
    for (const box of document.querySelectorAll("form input[role='combobox']")) {
      if (box.id && !single(box.id) && box.id.endsWith("-input")) out[box.id] = [];
    }
    out[ids.colour] = (f.colors || []).slice(0, 2);
    out[ids.source] = f.source || [];
    out[ids.age] = f.age ? [f.age] : [];
    out[ids.style] = [];                                 // never (the owner, 2026-10-12): Depop's Style stays empty
    for (const [name, values] of Object.entries(f.attributes || {})) out[ids.attribute.replace("{name}", name)] = values;
    for (const cid of Object.keys(out)) if (!T.byId(cid)) delete out[cid];
    return out;
  };

  // Every multi-select holds only our values: Depop's own chips removed. Returns how many were removed.
  async function chipsOurs(st, f) {
    let n = 0;
    for (const [cid, want] of Object.entries(planned(f))) {
      for (const b of chipButtons(cid)) {
        if (!want.some((w) => T.norm(w) === T.norm(chipValue(b)))) {
          st.notes.push(`removed '${chipValue(b)}' from ${cid} (Depop's own suggestion)`);
          await unfold(b);                               // a chip in the folded section: shown first
          await T.click(b);
          await T.until(() => !b.isConnected, 1500);
          n++;
        }
      }
    }
    return n;
  }

  // Our values a multi-select lost: added back (one it doesn't take is left out). Returns how many were added.
  async function addBack(st, f) {
    let n = 0;
    for (const [cid, want] of Object.entries(planned(f))) {
      for (const w of want) {
        if ((st.left[cid] || []).includes(w)) continue;
        if (!T.chipsOf(cid).some((c) => T.norm(c) === T.norm(w))) {
          st.notes.push(`'${w}' was gone from ${cid}: added back`);
          await choose(st, cid, w, { optional: true });
          n++;
        }
      }
    }
    return n;
  }

  // Boost's switch: a checkbox whose label offers the paid promotion (recorded 2026-10-06: "Promote your item in search
  // to help it sell faster. Pay an extra 12% fee, only if you sell.").
  const boosts = () => {
    const re = new RegExp(S().boost.text, "i");
    return T.$$(S().boost.selectors).filter((b) => re.test(T.norm((b.closest("label") || b.parentElement || b).textContent)));
  };

  // Depop Shipping. Recorded 2026-10-06: a radio pair (USPS / Other), USPS on by default. WO51 (live 2026-11-01): the
  // radios are gone — the "Shipping" section ([data-testid=national-shipping-section]) names "Depop Shipping (via
  // USPS)" as the only way, with "Shipping from" (her address, a radio checked) and the package size below. The form is
  // scrolled down and waited for (a section drawn late, or only after an earlier field); the section is found by its
  // test id, else by its heading's visible text; "Other" (manual shipping) is never chosen.
  const shippingSection = () => {
    const sel = S().shipping;
    const byId = T.$$(sel.section || []).find((el) => el.isConnected);
    if (byId) return byId;
    const re = new RegExp(sel.heading_text || "^shipping$", "i");
    const head = T.$$(["form h2", "form h3", "form [role='heading']"]).find((h) => re.test(T.norm(h.textContent)));
    return head ? (head.closest("section, [class*='section' i]") || head.parentElement) : null;
  };
  async function shipping(st, f) {
    const sel = S().shipping;
    const found = () => T.$(sel.selectors) || shippingSection();
    let el = found();
    for (let k = 0; !el && k < 4; k++) {                 // drawn late: the page scrolled to its end, then looked again
      window.scrollTo?.(0, document.body?.scrollHeight || 0);
      el = await T.until(found, 2500);
    }
    if (!el) {
      throw new T.SiteChanged(`shipping: not on the page (${[].concat(sel.selectors, sel.section || []).join(" | ")})`);
    }
    el.scrollIntoView?.({ block: "center" });
    const usps = T.$(sel.selectors);
    if (usps) {                                          // the old form: the USPS radio, on
      if (!usps.checked) await T.click(usps);
      if (!usps.checked) throw new Error("the Depop Shipping radio didn't take");
      st.shipping = f.shipping;
      return "Depop Shipping (radio)";
    }
    const section = shippingSection();
    const text = T.norm(section ? section.textContent : "");
    const provider = new RegExp(sel.provider_text || "depop shipping", "i");
    if (!provider.test(text)) {
      await T.screenshot("shipping");
      throw new T.SiteChanged(`shipping: the section doesn't name Depop Shipping ('${text.slice(0, 80)}')`);
    }
    const radios = section ? [...section.querySelectorAll(sel.address || "input[type='radio']")] : [];
    if (radios.length && !radios.some((r) => r.checked)) {
      await T.screenshot("shipping");
      throw new Error("shipping: no 'Shipping from' address is chosen on Depop's form");
    }
    st.shipping = f.shipping;
    await T.sleep(150);
    return "Depop Shipping (the form's only way)";
  }

  // Depop 2026-11-27 (live: the Mud Pie sweater, "Depop refused the form: Please select a gender | Gender: marked
  // invalid"): a Kids category shows a required Gender choice — div[role=radiogroup][aria-labelledby=gender-label]
  // with plain buttons (aria-pressed) Boys / Girls / Unisex. Ours pressed with a real click (one already pressed is
  // left alone); a job without one (a row mapped before this), or a value the form doesn't offer: its Unisex.
  const genderGroup = () => T.$$(S().gender?.selectors || []).find(T.visible) || null;
  const genderButtons = (g) => [...g.querySelectorAll(S().gender?.options || "button[aria-pressed]")];
  const genderText = (b) => (b.textContent || "").replace(/\s+/g, " ").trim();
  const genderShown = () => {
    const g = genderGroup();
    if (!g) return null;                                 // no such choice on this form (not a Kids category)
    const b = genderButtons(g).find((x) => x.getAttribute("aria-pressed") === "true");
    return b ? genderText(b) : "";
  };
  async function gender(st, f) {
    const kids = /^kids\b/i.test(String(f.category || ""));
    const g = await T.until(genderGroup, kids ? 3000 : 300);
    if (!g) return "no gender choice on this form";
    const want = f.gender || "Unisex";
    const buttons = genderButtons(g);
    const b = buttons.find((x) => T.norm(genderText(x)) === T.norm(want))
      || buttons.find((x) => T.norm(genderText(x)) === "unisex");
    if (!b) throw new T.SiteChanged(`gender: no '${want}' (offered: ${buttons.map(genderText).join(", ")})`);
    if (b.getAttribute("aria-pressed") !== "true") {
      await T.click(b);
      await T.until(() => (b.getAttribute("aria-pressed") === "true" ? true : null), 1500);
    }
    if (b.getAttribute("aria-pressed") !== "true") throw new Error("gender: the choice didn't take");
    st.gender = genderText(b);
    if (T.norm(st.gender) !== T.norm(want)) st.guesses.push(`Depop: gender set to ${st.gender} (its form has no '${want}')`);
    return st.gender;
  }

  T.sites.depop = {
    async fill(job, files, st) {
      const f = job.fields;
      const ids = S().combo.ids;
      await T.step("photos", st, async () => {         // all at once; up to 120 s for the thumbnails to show
        const input = await T.need(S().photos.selectors, "photos", { visible: false });
        const n = Math.min(files.length, 8);
        const asked = T.watchRequests();                // Depop's own upload calls, with their HTTP statuses
        st.attached = await T.attach(input, files.slice(0, 8), S().photos.drop);
        await T.waitCount(S().photos.thumbs, n, 60000);
        st.photosLoaded = await T.waitLoaded(S().photos.thumbs, n, 50000);
        // live 2026-10-20 (the leggings, 20 s after the Mac woke): 0 of 2 thumbnails in 110 s and the fill went on for
        // 137 s behind it — the missing ones are attached once more, then the step fails with the calls seen (a
        // publish ends here; a dry run records it and goes on)
        if (st.photosLoaded < n) {
          const have = T.$$(S().photos.thumbs).length;
          st.notes.push(`photos: ${st.photosLoaded} of ${n} shown — the missing ${n - have} attached again`);
          await T.attach(input, files.slice(have, 8), S().photos.drop);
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
      }, { limit: 150000 });
      // Depop fills colours, the brand and a package size by itself once the photos are up (recorded 2026-10-06). At
      // the fast pace its suggestions could land after our own picks and replace them (live 2026-10-07: the package
      // set to Medium after ours): they are waited for (8 s at most) and for the page to settle; ours go over them.
      await T.step("suggestions", st, async () => {
        const theirs = () => T.byId(ids.brand)?.value || T.byId(ids.package)?.value ||
          T.chipsOf(ids.colour).length;
        const came = await T.until(theirs, 8000);
        if (came) await T.quiet(600, 3000);
        return came ? "Depop's own came" : "none came";
      });
      await T.step("description", st, async () =>
        T.type(await T.need(S().description.selectors, "description"), job.copy.description));
      await T.step("category", st, async () =>
        choose(st, ids.category, f.category, { typed: f.category.split(" > ").pop(), category: true }));
      await T.step("gender", st, async () => gender(st, f));   // 2026-11-27: a Kids category's required Gender
      if (f.size) await T.step("size", st, async () => size(st, f.size));
      await T.step("brand", st, async () => (f.brand ? brand(st, f.brand, f.brand_typed, T.brandNames(f))
        : brandOther(st, null)), { limit: 60000 });       // WO35: Depop requires one — no brand is "Other"
      await T.step("condition", st, async () => choose(st, ids.condition, f.condition));
      // WO51: Depop allows two colours and puts its own in first (live 2026-11-01: Red + Pink, then our White had no
      // room) — its chips that aren't ours go before ours are added
      if ((f.colors || []).length) {
        await T.step("colour-room", st, async () => {
          const want = (f.colors || []).slice(0, 2);
          let n = 0;
          for (const b of chipButtons(ids.colour)) {
            if (!want.some((w) => T.norm(w) === T.norm(chipValue(b)))) {
              st.notes.push(`removed '${chipValue(b)}' from ${ids.colour} (Depop's own suggestion)`);
              await T.click(b);
              await T.until(() => !b.isConnected, 1500);
              n++;
            }
          }
          return `${n} removed`;
        });
      }
      for (const c of (f.colors || []).slice(0, 2)) {     // optional on Depop: one it doesn't offer is left out
        await T.step(ids.colour, st, async () => choose(st, ids.colour, c, { optional: true }));
      }
      for (const v of f.source || []) await T.step(ids.source, st, async () => choose(st, ids.source, v, { optional: true }));
      if (f.age) await T.step(ids.age, st, async () => choose(st, ids.age, f.age, { optional: true }));
      for (const [name, values] of Object.entries(f.attributes || {})) {
        const cid = ids.attribute.replace("{name}", name);
        for (const v of values) await T.step(`attributes.${name}`, st, async () => choose(st, cid, v, { optional: true }));
      }
      await T.step("price", st, async () => T.type(await T.need(S().price.selectors, "price"), String(job.price)));
      // Depop's SKU (WO33 A4): our item id — only the seller sees it; sales are matched by it, and Depop's Selling API
      // keys products by it.
      if (job.fields.sku && S().sku) {
        await T.step("sku", st, async () => T.type(await T.need(S().sku.selectors, "sku"), String(job.fields.sku)));
      }
      await T.step("shipping", st, async () => shipping(st, f));
      await T.step("package", st, async () => {
        const how = await packageAtLeast(st, ids.package, f.package_size, "before ours");
        st.package = T.byId(ids.package)?.value || null;
        return `${st.package || "none"} (${how})`;
      });
      // Boost is paid: never on. One that is on by itself is turned off, with a real click.
      for (const b of boosts().filter((x) => x.checked)) {
        await T.click(b);
        st.notes.push("Boost was on: turned off");
      }
      st.photosLoadedEnd = await T.waitLoaded(S().photos.thumbs, Math.min(files.length, 8), 15000);
      await T.screenshot("photos-end");
      // Depop's own suggestions that aren't ours: every multi-select keeps only the values we chose; a brand we didn't
      // ask for is cleared (the listing says only what the facts support).
      await T.step("tidy", st, async () => {
        await chipsOurs(st, f);
        // WO36 §4: the required single choices read back — one that isn't ours is chosen again, once (the category
        // first: the size and the attributes come after it)
        const leaf = String(f.category || "").split(" > ").pop();
        const valueOf = (cid) => T.byId(cid)?.value || "";
        if (st.picked[ids.category] && !st.categoryFallback && !catIs(valueOf(ids.category), f.category)) {
          st.notes.push(`the category read '${valueOf(ids.category)}': chosen again`);
          await choose(st, ids.category, f.category, { typed: leaf, category: true });
        }
        if (f.size && T.norm(valueOf(ids.size)) !== T.norm(f.size)) {
          st.notes.push(`the size read '${valueOf(ids.size)}': chosen again`);
          await size(st, f.size);
        }
        if (T.norm(valueOf(ids.condition)) !== T.norm(f.condition)) {
          st.notes.push(`the condition read '${valueOf(ids.condition)}': chosen again`);
          await choose(st, ids.condition, f.condition);
        }
        if (genderShown() !== null && T.norm(genderShown()) !== T.norm(st.gender || f.gender || "Unisex")) {
          st.notes.push(`the gender read '${genderShown()}': chosen again`);
          await gender(st, f);
        }
        const brandBox = T.byId(ids.brand);
        if ((!f.brand || st.brandOther) && brandBox && T.norm(brandBox.value) !== "other") {
          st.notes.push(`Depop changed the brand to '${brandBox.value}': set back to Other`);
          await brandOther(st, f.brand || null);
        }
        // A single choice Depop replaced after ours (its suggestions came late) with a SMALLER one: ours again — the
        // size chosen for this form (WO45: the nearest offered when Depop's menu has no "Extra small"), never one the
        // menu lacks; a bigger one of Depop's is kept (2026-10-22, the rule above packageAtLeast)
        const pkg = T.byId(ids.package);
        const pkgWant = st.packageChoice || f.package_size;
        if (pkgWant && pkg) {
          await T.until(() => ((pkg.value || "").trim() ? true : null), 3000);   // Depop redraws it after a chip change
          if (packageBelow(pkg.value, pkgWant)) {
            st.notes.push(`Depop changed the package size to '${pkg.value}' (below ${pkgWant}): set back`);
            await packageSize(st, ids.package, pkgWant);
          }
        }
        if (f.brand && !st.brandOther && brandBox && T.brandKey(brandBox.value) !== T.brandKey(st.brandChoice)) {
          st.notes.push(`Depop changed the brand to '${brandBox.value}': set back`);
          await brand(st, f.brand, f.brand_typed, T.brandNames(f));
        }
        await addBack(st, f);
        // WO37 (live 2026-10-12, twice): Depop put its own colour back AFTER this tidy — the page left to settle,
        // then the multi-selects read once more and set to ours again if they changed
        await T.quiet(1200, 6000);
        if (await chipsOurs(st, f) + await addBack(st, f)) {
          st.notes.push("Depop changed the form again after the tidy: set back once more");
          await T.quiet(800, 4000);
        }
        // live 2026-10-20 (the leggings): Depop's own package choice landed AFTER the set-back above and the form read
        // back Medium for our Small — looked at once more after the settle; one below ours is set back once more (the
        // size chosen for this form, never one the menu lacks), a bigger one of Depop's stays
        if (pkgWant && pkg && packageBelow(pkg.value, pkgWant)) {
          st.notes.push(`Depop changed the package size to '${pkg.value}' after the tidy (below ${pkgWant}): set back`);
          await packageSize(st, ids.package, pkgWant);
          await T.quiet(600, 3000);
        }
        for (const cid of Object.keys(planned(f))) clearTyped(cid);   // WO51: no leftover text in any multi-select
      }, { limit: 60000 });                                 // the checks, a size read again, the page left to settle
    },

    // WO41: the edit page's fields it left blank (live 2026-10-13: the Tory loafers' category, brand, condition and
    // colour came up empty and Save was refused) filled from the listing's own fields — only the blank ones, nothing
    // that shows a value is touched.
    async refill(job, st) {
      const f = job.fields || {};
      const ids = S().combo.ids;
      const of = (cid) => T.byId(cid)?.value || "";
      st.refilled = [];
      await T.quiet(600, 4000);
      if (f.category && !of(ids.category)) {
        await T.step("category", st, async () =>
          choose(st, ids.category, f.category, { typed: f.category.split(" > ").pop(), category: true }));
        st.refilled.push("category");
      }
      if (f.size && T.byId(ids.size) && !of(ids.size)) {
        await T.step("size", st, async () => size(st, f.size));
        st.refilled.push("size");
      }
      if (T.byId(ids.brand) && !of(ids.brand)) {
        await T.step("brand", st, async () => (f.brand ? brand(st, f.brand, f.brand_typed, T.brandNames(f))
          : brandOther(st, null)), { limit: 60000 });
        st.refilled.push("brand");
      }
      if (f.condition && !of(ids.condition)) {
        await T.step("condition", st, async () => choose(st, ids.condition, f.condition));
        st.refilled.push("condition");
      }
      if ((f.colors || []).length && T.byId(ids.colour) && !T.chipsOf(ids.colour).length) {
        for (const c of f.colors.slice(0, 2)) {
          await T.step(ids.colour, st, async () => choose(st, ids.colour, c, { optional: true }));
        }
        st.refilled.push("colour");
      }
      // WO71 (live 2026-11-27 8:21 PM: 13 of the day-14 cuts on Kids listings refused, "Please select a gender |
      // Gender: marked invalid" — posted before Depop asked for one): its Gender, when the edit page shows the choice
      // with none pressed — the item's own (Boys / Girls when sure or hers, else Unisex: the driver sends it)
      if (/^kids\b/i.test(String(f.category || "")) && (await T.until(genderGroup, 1500)) && !genderShown()) {
        await T.step("gender", st, async () => gender(st, f));
        st.refilled.push("gender");
      }
      if (st.refilled.length) st.notes.push(`blank on the edit page, filled from the listing: ${st.refilled.join(", ")}`);
    },

    // WO43: the category chosen again under the new department's heading ("Men > Footwear > Sneakers") and the size
    // on the menu that follows it (it reloads with the category), on the listing's edit page. Nothing else.
    async setFields(job, st) {
      const f = job.fields || {};
      const ids = S().combo.ids;
      const before = { condition: T.byId(ids.condition)?.value || "" };   // the listing's own
      if (f.category) {
        await T.step("category", st, async () =>
          choose(st, ids.category, f.category, { typed: f.category.split(" > ").pop(), category: true }));
        await T.step("gender", st, async () => gender(st, f));   // a Kids category asks for one (2026-11-27)
      }
      if (f.size) {
        await T.quiet(600, 4000);                        // the size menu follows the category
        await T.step("size", st, async () => size(st, f.size));
      }
      const of = (cid) => T.byId(cid)?.value || "";
      const condition = before.condition || f.condition;
      if (condition && !of(ids.condition)) {             // emptied with the category: the listing's own set back
        await T.step("condition", st, async () => choose(st, ids.condition, condition));
      }
      if (f.brand) {                                     // WO52 §0/§1: the brand itself changed (the owner's fix)
        await T.step("brand", st, async () => brand(st, f.brand, f.brand_typed || f.brand, T.brandNames(f)),
                     { limit: 60000 });
      }
    },
    fieldsSeen(job, st) {
      const ids = S().combo.ids;
      const of = (cid) => T.byId(cid)?.value || "";
      return { category: of(ids.category), size: of(ids.size), condition: of(ids.condition), brand: of(ids.brand),
               size_menu: st.sizeMenu || null, picked: st.picked ? { ...st.picked } : null };
    },

    // The form as it is: the single-selects' values, the multi-selects' chips (the category's input shows its leaf
    // name: our path when it is that name, chosen under the department heading).
    readBack(job, st) {
      const f = job.fields;
      const ids = S().combo.ids;
      const value = (sel) => {
        const el = T.$(sel);
        return el ? el.value : null;
      };
      const of = (cid) => T.byId(cid)?.value || "";
      const seen = {
        description: value(S().description.selectors), price: value(S().price.selectors),
        sku: S().sku ? value(S().sku.selectors) : null,
        photos: String(T.$$(S().photos.thumbs).length), photos_loaded: String(T.loaded(S().photos.thumbs)),
        package: of(ids.package) || null, shipping: st.shipping || null,
        package_choice: st.packageChoice || null,          // WO45: the size chosen when the menu lacked ours
        boost: boosts().some((b) => b.checked), boost_found: boosts().length, size_menu: st.sizeMenu || null,
      };
      const leaf = String(f.category || "").split(" > ").pop();
      const cat = of(ids.category);
      seen[ids.category] = cat ? [catIs(cat, f.category) && st.picked[ids.category] ? f.category
        : st.categoryFallback && (T.norm(cat) === "other" || catIs(cat, st.categoryFallback)) ? st.categoryFallback
          : cat] : [];
      seen.category_fallback = st.categoryFallback || null;      // WO52 §1: the family's Other, chosen on purpose
      if (genderShown() !== null) seen.gender = genderShown();    // 2026-11-27: only where the form has the choice
      for (const cid of [ids.condition, ids.size, ids.package]) if (of(cid)) seen[cid] = [of(cid)];
      seen[ids.brand] = of(ids.brand) || null;
      seen.brand_choice = st.brandChoice || null;         // WO36: what the brand step picked, and how
      for (const cid of Object.keys(planned(f))) seen[cid] = T.chipsOf(cid);
      seen.left = st.left;                                 // WO36 §3: optional values the form didn't offer
      seen.reworded = st.reworded || {};                   // WO52 §2: an option in the site's new wording (the model's)
      seen.typed_left = T.typedLeft();                     // WO51: text typed in a multi-select that never became a chip
      return seen;
    },

    submitButtons() {
      const re = new RegExp(S().submit.text, "i");
      return T.$$(S().submit.selectors).filter((b) => T.visible(b) && re.test(T.norm(b.textContent)));
    },

    async submit(job, st) {
      const buttons = this.submitButtons();
      if (buttons.length !== 1) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "submit", page: "form",
                        message: `${buttons.length} Post buttons: never a guess` });
      }
      if (boosts().some((b) => b.checked)) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "submit", page: "form", message: "Boost is on" });
      }
      // one last look at the package size right before the click (live 2026-10-20: Depop's own choice landed after
      // the tidy) — a size Depop moved BELOW ours is chosen again (twice at most: its own may land once more on the
      // pick), a bigger one of Depop's stays; 2026-10-22: a size that can't be set back no longer stops the listing —
      // the form's own (non-empty) size goes, said in the notes (a note event: the row's "check:" line)
      const ids = S().combo.ids;
      const pkg = T.byId(ids.package);
      const pkgWant = st.packageChoice || (job.fields && job.fields.package_size);
      const text = (e) => String(e && e.message ? e.message : e).slice(0, 200);
      if (pkg && pkgWant) {
        for (let look = 0; look < 2 && packageBelow(pkg.value, pkgWant); look++) {
          const was = (pkg.value || "").trim() || "nothing";
          try {
            await packageSize(st, ids.package, pkgWant);
            T.emit({ event: "progress", job_id: job.job_id,
                     what: `the package size had moved to '${was}' before the click: ${pkg.value} chosen again` });
            await T.quiet(800, 3000);
          } catch (e) {
            if (!(pkg.value || "").trim()) {
              return T.emit({ event: "error", job_id: job.job_id, stage: "submit", page: "form",
                              message: `the package size is empty before the click and couldn't be set: ${text(e)}` });
            }
            T.emit({ event: "progress", job_id: job.job_id,
                     what: `the package size moved to '${was}' before the click and couldn't be set back (${text(e)})` });
            break;
          }
        }
        if (packageBelow(pkg.value, pkgWant)) {
          T.emit({ event: "note", job_id: job.job_id,
                   text: `package '${pkg.value}' at the click, below the plan (${pkgWant}) — Depop's own choice; check the label when it sells` });
        }
      }
      T.emit({ event: "step", job_id: job.job_id, name: "submit", ok: true, clicked: true,
               detail: pkg ? `package ${(pkg.value || "").trim() || "none"}` : null });
      await T.click(buttons[0]);                                        // exactly once
    },

    // The listing page (recorded 2026-10-07: Post lands on /products/<slug>/manage/): its JSON-LD carries our
    // description (the title its first line), the price and one image per photo; Depop's own h1 is a name it makes up,
    // never compared. The shop link gives the shop's name (the shop check's page).
    async verify(job) {
      const script = await T.waitFor(S().listing_title.selectors, { timeout: 10000, visible: false });
      let ld = {};
      try { ld = JSON.parse(script?.textContent || "{}"); } catch (e) { /* the DOM below */ }
      const text = (sel) => (T.$(sel)?.textContent || "").replace(/\s+/g, " ").trim();
      const description = String(ld.description || "");
      const title = description.split("\n")[0].trim() || String(ld.name || "");
      const price = text(S().listing_price.selectors) || (ld.offers?.price ? `$${ld.offers.price}` : "");
      const photos = Array.isArray(ld.image) ? ld.image.length : T.$$(S().listing_photos.selectors).length;
      const first = Array.isArray(ld.image) && ld.image.length ? String(ld.image[0]?.url || ld.image[0])
        : (T.$(S().listing_photos.selectors)?.getAttribute("src") || null);   // WO37: the cover, checked after a fix
      const attributes = text(S().listing_attributes.selectors);
      const href = T.$(S().shop_link.selectors)?.getAttribute("href") || "";
      const shop = (href.match(/^\/([^/?#]+)\/?/) || [])[1] || null;
      return { url: location.href, title, price, photos, first_photo: first, attributes, shop, skus: skusShown(),
               product: String(ld["@type"] || "") === "Product" || !!ld.offers,
               availability: String(ld.offers?.availability || "") || null,
               body: [title, price, attributes, description].join("\n").slice(0, 3000) };
    },

    // WO35: Post lands on Depop's success page ("Nice! It's listed", /products/create/success/?productId=<n>, live
    // 2026-10-09) — its "View listing" link is the new listing's /products/<slug>/manage/ page: that address is the
    // listing's (the driver then reads the SKU there). The seller's /manage/ landing (2026-10-07) is a listing page.
    async landed(job, st) {
      const step = S().view_listing;
      const re = new RegExp(step.text, "i");
      const link = await T.until(() => T.$$(step.selectors).find((a) => /\/products\/[^/]+\/manage\/?$/.test(
        new URL(a.getAttribute("href") || "", location.href).pathname) || re.test(T.norm(a.textContent))), 10000);
      if (!link) return "no View listing link";
      const url = new URL(link.getAttribute("href"), location.href).href;
      return { url, how: "the success page's View listing" };
    },

    // WO33, the owner's decision (2026-10-08): Depop's take-down DELETES the listing — its page offers no Mark as
    // sold. On our listing's page (/products/<slug>/manage/): already sold (its JSON-LD says SoldOut) → nothing pressed,
    // "sold" (the group hears it sold twice); else the bin next to Copy listing, the "Delete listing" window, and its
    // Delete listing button — pressed once. The driver then opens the address again: gone = taken down.
    async delist(job, st) {
      if (soldOut()) {
        await T.screenshot("sold");
        return T.emit({ event: "result", job_id: job.job_id, sold: true, url: location.href });
      }
      const dialog = await openDeleteWindow(job);
      if (!dialog) return;
      const yes = button(dialog, S().delete_confirm.text);
      if (!yes) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "delete_confirm", page: "listing",
                        message: "the Delete listing window has no Delete listing button" });
      }
      T.emit({ event: "step", job_id: job.job_id, name: "delete_listing", ok: true, clicked: true });
      await T.click(yes);
      await T.until(() => !dialog.isConnected || !T.visible(dialog), 15000);
      await T.screenshot("deleted");
      T.emit({ event: "result", job_id: job.job_id, delete_pressed: true, url: location.href });
    },

    // WO33, the owner's practice run: the bin pressed, the window recorded, Cancel pressed — never Delete listing —
    // and the listing checked still live.
    async practice(job, st) {
      const dialog = await openDeleteWindow(job);
      if (!dialog) return;
      const seen = { title: T.norm(T.$("h1, h2, h3, [class*='title' i]", dialog)?.textContent || "").slice(0, 80),
                     text: T.norm(dialog.textContent).slice(0, 300),
                     buttons: T.$$("button", dialog).filter(T.visible).map((b) => T.norm(b.textContent || b.getAttribute("aria-label") || "")) };
      await T.screenshot("delete-window");
      const cancel = button(dialog, S().delete_cancel.text);
      if (!cancel) {
        return T.emit({ event: "error", job_id: job.job_id, stage: "delete_cancel", page: "listing",
                        message: `the window has no Cancel (${JSON.stringify(seen).slice(0, 300)})` });
      }
      await T.click(cancel);
      const closed = await T.until(() => !dialog.isConnected || !T.visible(dialog), 6000);
      const live = await stillThere(job.check_url || location.href);
      await T.screenshot("after-cancel");
      T.emit({ event: "result", job_id: job.job_id, practice: true, window: seen, closed: !!closed, live });
    },

    // WO33: the take-down control (Mark as sold) looked for on our listing's page — never clicked; the page and its
    // picture are the evidence the selector is recorded from.
    async probe(job, st) {
      // WO33: Depop's take-down is the delete (its page has no Mark as sold) — the bin looked for, never pressed
      const button = await T.until(() => T.$$(S().delete_button.selectors).find(T.visible), 6000);
      await T.screenshot("probe");
      T.emit({ event: "result", job_id: job.job_id, probe: true, found: !!button, url: location.href,
               text: button ? (button.getAttribute("aria-label") || button.textContent).replace(/\s+/g, " ").trim() : null });
    },

    // WO38: the sold orders, read only — Depop's receipts JSON when its API host answers (with the page's own sign-in
    // token, which never leaves this page), else the list as drawn: each receipt's id (its link) and its status word.
    // Only our fields leave the page (never the buyer: the receipt's other fields stay here).
    async orders(job) {
      const token = (document.cookie.match(/(?:^|;\s*)access_token=([^;]+)/) || [])[1];
      let note = token ? null : "no sign-in token on the page";
      if (token) {
        try {
          const url = T.selectors.depop.orders?.json
            || "https://webapi.depop.com/presentation/api/v1/receipts/?role=seller&limit=24";
          const r = await fetch(url, { credentials: "omit", headers: { Accept: "application/json",
                                                                       Authorization: `Bearer ${decodeURIComponent(token)}` } });
          note = `receipts JSON ${r.status}`;
          if (r.ok) {
            const data = await r.json();
            const list = receiptsOf(data);
            if (list.length) return { source: "json", orders: list, note };
            note += ` — its shape: ${JSON.stringify(T.scrub(data, "", 0, 2)).slice(0, 1500)}`;
          }
        } catch (e) {
          note = `receipts JSON: ${String(e && e.message ? e.message : e).slice(0, 80)}`;
        }
      }
      await T.until(() => soldRows().length > 0 || null, 15000);
      await T.quiet(800, 5000);
      return { source: "page", orders: soldRows(), note };
    },

    // WO72: ONE sale's status from its receipt — the data its sold-item page draws (live 2026-11-29: that page calls
    // webapi.depop.com/presentation/api/v1/receipts/<purchase id>/ with its sign-in token: status, lines[sku, slug],
    // shipping_details.parcels[state, shipment_timestamp]), read only, with the token, without cookies. A sale with
    // no purchase id (the photo check found it sold): the receipts sold near it (the list, newest first), each one's
    // own receipt until one carries our SKU or the listing's slug (6 at most). Only the status words, their times, the
    // purchase id and how it was matched leave the page — never the buyer, the address or the tracking number.
    async saleStatus(job) {
      const sale = job.sale || {};
      const token = (document.cookie.match(/(?:^|;\s*)access_token=([^;]+)/) || [])[1];
      if (!token) throw new Error("no sign-in token on the page");
      const get = async (url) => {
        const r = await fetch(url, { credentials: "omit", headers: { Accept: "application/json",
                                                                       Authorization: `Bearer ${decodeURIComponent(token)}` } });
        if (!r.ok) return { http: r.status };
        try { return { http: r.status, data: await r.json() }; } catch (e) { return { http: r.status }; }
      };
      const one = String(T.selectors.depop.receipt?.json || "https://webapi.depop.com/presentation/api/v1/receipts/{id}/");
      const linesOf = (d) => [].concat(d?.lines || [], d?.line_items || [], d?.items || []).filter((l) => l && typeof l === "object");
      const ours = (d) => linesOf(d).some((l) => (sale.item_id && String(l.sku || "").split("-r")[0] === sale.item_id)
        || (sale.slug && String(l.slug || "") === sale.slug));
      let receipt = null;
      let how = null;
      let read = 0;
      if (/^\d{6,}$/.test(String(sale.order_id || ""))) {
        const got = await get(one.replace("{id}", sale.order_id));
        if (!got.data) return { found: false, order_id: String(sale.order_id), error: `its receipt answered ${got.http}` };
        receipt = got.data;
        how = "purchase id";
        read = 1;
      } else {
        const list = await get(String(T.selectors.depop.orders?.json
          || "https://webapi.depop.com/presentation/api/v1/receipts/?role=seller&limit=24"));
        if (!list.data) return { found: false, error: `the receipts list answered ${list.http}` };
        const sold = Date.parse(sale.sold_at || "");
        const all = receiptsRaw(list.data);
        const near = all.filter((r) => {
          const t = Date.parse(r.sold_timestamp || "");
          return Number.isNaN(sold) || Number.isNaN(t) || (t >= sold - 4 * 86400000 && t <= sold + 86400000);
        });
        for (const r of near.slice(0, 6)) {
          const got = await get(one.replace("{id}", String(r.purchase_id || r.id)));
          read++;
          if (got.data && ours(got.data)) { receipt = got.data; how = sale.item_id ? "our SKU" : "the listing's slug"; break; }
        }
        if (!receipt) {
          // the list's own dates (only dates leave the page): a sale with no receipt near it isn't one Depop holds
          const days = all.map((r) => String(r.sold_timestamp || "").slice(0, 10)).filter(Boolean).sort();
          const span = days.length ? `, sold ${days[0]} … ${days[days.length - 1]}` : "";
          return { found: false, note: `the receipts list holds ${all.length}${span}; ${read} near the sale read: `
            + "none carries our SKU or slug" };
        }
      }
      const parcels = [].concat(receipt.shipping_details?.parcels || [], receipt.parcels || []);
      const parcel = parcels[0] || {};
      const words = [receipt.status, receipt.receiptStatus, parcel.state, parcel.parcel_status, parcel.parcelStatus]
        .filter((x) => typeof x === "string" && x);
      const delivered = parcel.delivery_timestamp || parcel.delivered_at || null;
      return { found: true, order_id: String(receipt.purchase_id || receipt.purchaseId || sale.order_id || ""),
               via: "order page", matched: how, ours: ours(receipt), receipts_read: read,
               status_text: [...new Set(words)].join(" / ").slice(0, 120) || null,
               shipped_at: parcel.shipment_timestamp || parcel.shipped_at || parcel.shipmentTimestamp || null,
               delivered_at: delivered };
    },

    async find(job, st) {
      if (Array.isArray(job.states)) {                  // WO56 §0.3: listings the bulk read lacked, by their own pages
        await T.waitFor(S().shop_links.selectors, { timeout: 8000, visible: false });   // a tile: the control
        return T.emit({ event: "result", job_id: job.job_id, ...(await statesOf(job)), url: location.href });
      }
      let bulk = null;
      if (job.all) {                                    // WO45 follow-up: every product's price, state, photo count
        bulk = await shopAll(job);                      // from Depop's own products JSON, never a listing page each
        if (bulk && !bulk.failed) return T.emit({ event: "result", job_id: job.job_id, ...bulk });
      }
      await T.waitFor(S().shop_links.selectors, { timeout: 8000, visible: false });   // the shop's tiles
      await T.quiet(600, 3000);
      await T.sleep(150);
      const scrolled = job.all ? await allTiles() : null;   // WO56 §0.3: the bulk read's fallback reads every tile
      const listings = [];
      const seen = new Set();
      for (const a of T.$$(S().shop_links.selectors)) {
        if (seen.has(a.href)) continue;
        seen.add(a.href);
        listings.push({ url: a.href, text: (a.getAttribute("title") || a.textContent || "").replace(/\s+/g, " ").trim() });
      }
      T.emit({ event: "result", job_id: job.job_id, listings, source: "page",
               ...(scrolled ? { complete: scrolled.complete, pages: scrolled.turns,
                                note: `the products JSON didn't answer (${(bulk?.tried || []).join("; ").slice(0, 300)
                                  || "no address"}): the shop page's tiles, scrolled ${scrolled.turns} times`
                                  + (scrolled.complete ? "" : " — not to its end"),
                                tried: bulk?.tried || [] } : {}) });
    },
  };
})();
