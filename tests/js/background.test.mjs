// WO54 §4: the Thrift crosslister's background service worker (ext/background.js) in Node's vm, with a stand-in for the
// chrome.* APIs it uses — no browser. Live 2026-11-09: the Thrift Chrome, started at 1 AM with --restore-last-session
// and a Vinted start page, held 9.6 GB in 51 pages on her 8 GB laptop; two of them burned a core each until 9:35 AM, and
// the tidy had skipped them (the active tab of a window, pages off the three sites). Checked here: the worker connects
// by itself in a Chrome started with no window; a site's window is created unfocused and nothing ever focuses one; a
// job's tab is its own window's active tab; the tidy closes every page no running job holds (the idle pages, the page
// left for the owner, a page she just looked at and a page just born aside), also while a job runs; the pings carry
// her focus and the tab count. Run: node --test tests/js/background.test.mjs (pytest runs it: tests/test_ext_js.py).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const ROOT = new URL("../../", import.meta.url);
const SOURCE = readFileSync(new URL("ext/background.js", ROOT), "utf8");
const SELECTORS = readFileSync(new URL("ext/selectors.json", ROOT), "utf8");
const EXT = "chrome-extension://thrift/";
const MIN = 60 * 1000;
const UNSEEN_MS = 15 * MIN;                   // background.js UNSEEN

function event() {
  const fns = [];
  return { fns, addListener: (fn) => fns.push(fn), removeListener: (fn) => fns.splice(fns.indexOf(fn), 1),
           fire: (...args) => Promise.all(fns.map((fn) => fn(...args))) };
}

// background.js in a fresh realm: `tabs` / `windows` are what this Chrome holds when the worker starts.
function load({ tabs = [], windows = [], token = "tok-" + "x".repeat(30), local = {}, session = {},
                jobsNext = null } = {}) {
  const calls = [];
  const stores = { local: { token, ...local }, session: { ...session } };   // WO56b: storage as a load left it
  const area = (name) => ({
    get: async (keys) => {
      const s = stores[name];
      const list = keys == null ? Object.keys(s) : Array.isArray(keys) ? keys : [keys];
      return JSON.parse(JSON.stringify(Object.fromEntries(list.filter((k) => k in s).map((k) => [k, s[k]]))));
    },
    set: async (obj) => { Object.assign(stores[name], JSON.parse(JSON.stringify(obj))); },
  });
  const st = { tabs: new Map(), windows: new Map(), next: 500 };
  for (const w of windows) st.windows.set(w.id, { type: "normal", focused: false, state: "normal", ...w });
  for (const t of tabs) st.tabs.set(t.id, { active: false, windowId: 1, status: "complete", ...t });
  const chrome = {
    runtime: { getURL: (p) => EXT + p, getManifest: () => ({ version: "0.1.0" }), reload: () => calls.push(["reload"]),
               onMessage: event(), onInstalled: event(), onStartup: event() },
    storage: { local: area("local"), session: area("session"), onChanged: event() },
    alarms: { get: async () => null, create: async (name, o) => calls.push(["alarms.create", name, o]), onAlarm: event() },
    management: { getSelf: async () => ({ installType: "development" }) },
    windows: {
      WINDOW_ID_NONE: -1,
      create: async (o) => {
        const id = st.next++;
        st.windows.set(id, { id, type: "normal", focused: !!o.focused, state: o.state || "normal" });
        calls.push(["windows.create", o]);
        if (o.tabId != null) {                         // WO56: an existing tab moved into a new window of its own
          const t = st.tabs.get(o.tabId);
          t.windowId = id;
          t.active = true;
          return { id, tabs: [{ id: o.tabId }] };
        }
        const tabId = st.next++;
        st.tabs.set(tabId, { id: tabId, windowId: id, url: o.url, active: true, status: "complete" });
        return { id, tabs: [{ id: tabId }] };
      },
      get: async (id) => { if (!st.windows.has(id)) throw new Error("No window with id"); return st.windows.get(id); },
      getAll: async () => [...st.windows.values()],
      getLastFocused: async () => {
        const all = [...st.windows.values()];
        const w = all.find((x) => x.focused) || all[0];
        if (!w) throw new Error("No last-focused window");
        return { ...w, tabs: [...st.tabs.values()].filter((t) => t.windowId === w.id) };
      },
      update: async (id, o) => {
        calls.push(["windows.update", id, o]);
        const w = st.windows.get(id);
        if (w && o.focused) for (const other of st.windows.values()) other.focused = other.id === id;
        if (w) Object.assign(w, o.state ? { state: o.state } : {}, o.focused != null ? { focused: !!o.focused } : {});
        return w;
      },
      onFocusChanged: event(),
    },
    tabs: {
      create: async (o) => {
        const id = st.next++;
        const t = { id, windowId: o.windowId, url: o.url, active: !!o.active, status: "complete" };
        st.tabs.set(id, t);
        calls.push(["tabs.create", o]);
        return t;
      },
      get: async (id) => { if (!st.tabs.has(id)) throw new Error("No tab with id"); return st.tabs.get(id); },
      query: async (q = {}) => [...st.tabs.values()].filter((t) => q.windowId == null || t.windowId === q.windowId),
      remove: async (ids) => {
        for (const id of [].concat(ids)) st.tabs.delete(id);
        calls.push(["tabs.remove", [].concat(ids)]);
      },
      update: async (id, o) => { calls.push(["tabs.update", id, o]); return st.tabs.get(id); },
      sendMessage: async () => ({ ok: true }),
      captureVisibleTab: async () => "data:image/png;base64,AAAA",
      onUpdated: event(), onRemoved: event(), onActivated: event(), onCreated: event(),
    },
    scripting: { executeScript: async (o) => (o && o.func ? [{ frameId: 0, result: [0, 25, 1440, 875] }] : []) },
  };
  const sockets = [];
  class FakeSocket {
    static OPEN = 1;
    static CONNECTING = 0;
    constructor(url) { this.url = url; this.readyState = 0; this.sent = []; sockets.push(this); }
    send(data) { this.sent.push(JSON.parse(data)); }
    close() { this.readyState = 3; if (this.onclose) this.onclose(); }
  }
  const posted = [];                                 // events sent over HTTP (the bridge's POST /events)
  const fetched = [];                                // WO56b: every request to the bridge, with its headers
  const fetch = async (u, init = {}) => {
    if (String(u).startsWith(EXT)) {
      return { ok: true, arrayBuffer: async () => new TextEncoder().encode(String(u)).buffer,
               json: async () => JSON.parse(SELECTORS) };
    }
    fetched.push({ url: String(u), headers: { ...(init.headers || {}) } });
    if (jobsNext && String(u).endsWith("/jobs/next")) return jobsNext(init);
    if (String(u).endsWith("/events")) {
      posted.push(JSON.parse(init.body));
      return { ok: true, status: 200, json: async () => ({ commands: [] }) };
    }
    return { ok: false, status: 204, json: async () => ({}) };     // GET /jobs/next: nothing waiting
  };
  const timers = [];
  const keep = (t) => { if (t && t.unref) t.unref(); timers.push(t); return t; };
  const ctx = vm.createContext({
    chrome, WebSocket: FakeSocket, fetch, console, TextEncoder, crypto: globalThis.crypto, URL, URLSearchParams, btoa,
    setTimeout: (fn, ms) => keep(setTimeout(fn, ms)), clearTimeout,
    setInterval: (fn, ms) => keep(setInterval(fn, ms)), clearInterval,
  });
  vm.runInContext(SOURCE, ctx, { filename: "ext/background.js" });
  const ev = (code) => vm.runInContext(code, ctx);
  return { chrome, calls, stores, st, sockets, posted, fetched, ev,
           stop: () => timers.forEach((t) => clearTimeout(t)) };
}

const plain = (v) => JSON.parse(JSON.stringify(v));     // values from the worker's realm, as data
const flush = async (n = 20) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };

async function connected(x) {
  await flush();
  // WO70: on a loaded machine the worker opens its socket a little later (its files' hash first, a real timer):
  // waited for (5 s at most) instead of read at once (live 2026-11-26, the full run: "Cannot set properties of
  // undefined (setting 'readyState')")
  for (let i = 0; i < 100 && !x.sockets.length; i++) await new Promise((r) => setTimeout(r, 50));
  const sock = x.sockets.at(-1);
  sock.readyState = 1;
  sock.onopen();
  await sock.onmessage({ data: JSON.stringify({ type: "welcome", ext_hash: "h" }) });
  await flush();
  return sock;
}

test("a Thrift Chrome started with no window: the worker connects by itself and says hello", async () => {
  const x = load();
  try {
    await flush();
    assert.equal(x.sockets.length, 1, "the top-level connect() opened the socket");
    assert.equal(x.sockets[0].url, "ws://127.0.0.1:8765/ext");
    assert.equal(x.chrome.runtime.onStartup.fns.length, 1, "runtime.onStartup wakes the worker with the profile");
    assert.ok(x.calls.some(([what, name]) => what === "alarms.create" && name === "poll"), "the alarm: the second way in");
    await x.chrome.runtime.onStartup.fire();
    await flush();
    assert.equal(x.sockets.length, 1, "a start while connecting opens no second socket");
    x.sockets[0].readyState = 1;
    x.sockets[0].onopen();
    assert.equal(x.sockets[0].sent[0].type, "hello");
    assert.equal(x.sockets[0].sent[0].token, "tok-" + "x".repeat(30));
    assert.equal(x.st.windows.size, 0, "it opened no window and no page");
  } finally { x.stop(); }
});

test("a job opens its site's window unfocused, its tab active in that window, and nothing focuses a window", async () => {
  const x = load();
  try {
    const sock = await connected(x);
    const job = { job_id: "vinted-1", site: "vinted", mode: "verify", listing_url: "https://www.vinted.com/items/1" };
    await sock.onmessage({ data: JSON.stringify({ type: "job", job }) });
    await flush(60);
    const made = x.calls.filter(([what]) => what === "windows.create").map(([, o]) => o);
    assert.equal(made.length, 1);
    assert.equal(made[0].focused, false);
    assert.equal(made[0].state, "normal", "never minimized: its job tab would be a hidden page");
    assert.match(made[0].url, /idle\.html\?site=vinted$/);
    const opened = x.calls.filter(([what]) => what === "tabs.create").map(([, o]) => o);
    assert.equal(opened.length, 1);
    assert.equal(opened[0].active, true, "the job's tab is its own window's active tab (a hidden page stalls)");
    assert.equal(opened[0].url, job.listing_url);
    const win = [...x.st.windows.values()][0];
    assert.equal(opened[0].windowId, win.id);
    assert.equal(win.focused, false);
    assert.deepEqual(x.calls.filter(([what]) => what === "windows.update"), [], "no window is ever focused or raised");
    assert.ok(sock.sent.some((m) => m.type === "event" && m.event === "progress" && m.what === "tab opened"));
  } finally { x.stop(); }
});

test("nothing in the worker ever focuses a window or opens a tab of its own accord — but the owner's \"show\"", () => {
  // WO56: the one window ever focused is a human step's own, on the owner's "show" (showStep), and the one ever
  // minimized is that same window when its 5 minutes are over (hideStep) — never a site's window, never a job's tab.
  // WO69: and the one ever sized and placed on the screen is that same window too (sizeStep, called by showStep)
  const fn = (name) => SOURCE.match(new RegExp(`async function ${name}\\([\\s\\S]*?\\r?\\n}\\r?\\n`))[0];
  const rest = SOURCE.replace(fn("showStep"), "").replace(fn("hideStep"), "").replace(fn("sizeStep"), "");
  assert.doesNotMatch(rest, /focused:\s*true/);
  assert.doesNotMatch(rest, /windows\.update\(/);
  assert.doesNotMatch(rest, /state:\s*"minimized"/);
  assert.match(fn("showStep"), /windows\.update\(tab\.windowId, \{ focused: true, state: "normal" \}\)/);
  assert.match(fn("hideStep"), /windows\.update\(tab\.windowId, \{ state: "minimized" \}\)/);
  assert.match(fn("showStep"), /await sizeStep\(mine\.window, tab\.id, place, of\)/);
  assert.match(SOURCE, /windows\.create\(\{ url: idle, focused: false, state: "normal" \}\)/);
});

function stage(now) {
  // window 1: the Vinted window (its idle page, the job's tab, a popup the job's page opened, a second idle page);
  // window 2: a window of old pages (a Vinted home page with ads that was its active tab, her eBay page, a Google
  // search), and pages the tidy keeps: one she looked at a minute ago, one born 10 s ago, the login page left for her
  const tabs = [
    { id: 1, windowId: 1, url: `${EXT}idle.html?site=vinted` },
    { id: 2, windowId: 1, url: "https://www.vinted.com/items/new", active: true },
    { id: 3, windowId: 1, url: "https://www.vinted.com/oauth", openerTabId: 2 },
    { id: 4, windowId: 1, url: `${EXT}idle.html?site=vinted` },
    { id: 5, windowId: 2, url: "https://www.vinted.com/", active: true },
    { id: 6, windowId: 2, url: "https://www.ebay.com/sl/sell" },
    { id: 7, windowId: 2, url: "https://www.google.com/search?q=x" },
    { id: 8, windowId: 2, url: "https://www.depop.com/products/create/" },
    { id: 9, windowId: 2, url: "https://www.depop.com/login/" },
    { id: 10, windowId: 2, url: "https://www.vinted.com/member/1" },
  ];
  const x = load({ tabs, windows: [{ id: 1 }, { id: 2 }] });
  x.ev("jobs").vinted = { job_id: "vinted-9", site: "vinted", mode: "publish", tabId: 2, windowId: 1, clicked: false,
                          started: now - MIN, job: {} };
  x.ev("seenAt")[8] = now - MIN;                        // she looked at it a minute ago (logging in?)
  x.ev("bornAt")[10] = now - 10 * 1000;                 // just made: a job's tab between its creation and its job
  x.stores.session.left_open = { depop: { tab: 9, at: now - 5 * MIN } };
  return x;
}

test("the tidy closes every page no running job holds — also while a job runs — whatever its site", async () => {
  const now = Date.now();
  const x = stage(now);
  try {
    await flush();
    await x.ev("tidyTabs")(now, true);
    const closed = x.calls.filter(([what]) => what === "tabs.remove").flatMap(([, ids]) => ids).sort((a, b) => a - b);
    assert.deepEqual(closed, [4, 5, 6, 7], "the second idle page, the old active Vinted page, her eBay page, Google");
    for (const kept of [1, 2, 3, 8, 9, 10]) assert.ok(x.st.tabs.has(kept), `tab ${kept} kept`);
    assert.deepEqual(x.posted.filter((e) => e.event === "tidied"),
                     [{ event: "tidied", closed: 4, kept: 6, tabs: 10, why: { unheld: 4 } }]);   // every run told
  } finally { x.stop(); }
});

test("once the job is over its popup goes; the page left for her goes after 6 hours; a page she left 15 min ago goes",
     async () => {
  const now = Date.now();
  const x = stage(now);
  try {
    await flush();
    delete x.ev("jobs").vinted;                          // the job ended (its own tab closed by finish())
    x.st.tabs.delete(2);
    await x.ev("tidyTabs")(now, true);
    let closed = x.calls.filter(([what]) => what === "tabs.remove").flatMap(([, ids]) => ids);
    assert.ok(closed.includes(3), "the popup the job's page opened");
    assert.ok(!closed.includes(9) && !closed.includes(8));
    const later = now + 6 * 60 * MIN + 1000;
    await x.ev("tidyTabs")(later, true);
    closed = x.calls.filter(([what]) => what === "tabs.remove").flatMap(([, ids]) => ids);
    assert.ok(closed.includes(9), "the login page left for her: 6 hours at most");
    assert.ok(closed.includes(8), "a page she last looked at long ago");
    assert.ok(x.st.tabs.has(1), "the window's idle page stays");
  } finally { x.stop(); }
});

test("a page she is looking at now is never closed under her hands", async () => {
  const now = Date.now();
  const x = load({ tabs: [{ id: 6, windowId: 2, url: "https://www.ebay.com/sl/sell", active: true }],
                   windows: [{ id: 2, focused: true }] });
  try {
    await flush();
    await x.ev("tidyTabs")(now, true);
    assert.deepEqual(x.calls.filter(([what]) => what === "tabs.remove"), []);
    x.st.windows.get(2).focused = false;               // she went back to her own apps
    await x.ev("tidyTabs")(now + UNSEEN_MS + 1000, true);
    assert.deepEqual(x.calls.filter(([what]) => what === "tabs.remove").flatMap(([, ids]) => ids), [6]);
  } finally { x.stop(); }
});

test("no tidy while a job's tab is being opened (its id isn't known yet)", async () => {
  const now = Date.now();
  const x = load({ tabs: [{ id: 6, windowId: 2, url: "https://www.vinted.com/" }], windows: [{ id: 2 }] });
  try {
    await flush();
    x.ev("jobs").depop = { job_id: "depop-1", site: "depop", mode: "publish", tabId: null, started: now, job: {} };
    await x.ev("tidyTabs")(now, true);
    assert.deepEqual(x.calls.filter(([what]) => what === "tabs.remove"), []);
  } finally { x.stop(); }
});

test("each ping says whether a Thrift Chrome window has her focus, and its tabs and windows", async () => {
  const x = load({ tabs: [{ id: 1, windowId: 1, url: `${EXT}idle.html?site=vinted`, active: true }],
                   windows: [{ id: 1 }] });
  try {
    const sock = await connected(x);
    await x.ev("ping")();
    let p = sock.sent.filter((m) => m.type === "ping").at(-1);
    assert.equal(p.using, false);
    assert.equal(p.tabs, 1);
    assert.equal(p.windows, 1);
    x.st.windows.get(1).focused = true;
    await x.ev("ping")();
    p = sock.sent.filter((m) => m.type === "ping").at(-1);
    assert.equal(p.using, true);
  } finally { x.stop(); }
});

// ---------------------------------------------------------------- WO56: human steps

// A Vinted job's page met a CAPTCHA: the job ends there (its page left for the owner), then the bridge names the step.
async function heldCaptcha() {
  const now = Date.now();
  const x = load({ tabs: [{ id: 1, windowId: 1, url: `${EXT}idle.html?site=vinted` },
                          { id: 2, windowId: 1, url: "https://www.vinted.com/items/new", active: true }],
                   windows: [{ id: 1 }] });
  const asked = [];
  x.page = "captcha";
  x.chrome.tabs.sendMessage = async (id, msg) => {
    asked.push([id, msg]);
    return msg.type === "classify" ? { page: x.page, url: "https://www.vinted.com/items/new", title: "Vinted" } : { ok: true };
  };
  x.asked = asked;
  const sock = await connected(x);
  x.sock = sock;
  x.stores.session.windows = { vinted: { windowId: 1, idleTabId: 1 } };
  x.ev("jobs").vinted = { job_id: "vinted-7", site: "vinted", mode: "publish", tabId: 2, windowId: 1, clicked: false,
                          delivered: true, started: now - MIN, job: {} };
  await x.chrome.runtime.onMessage.fire({ type: "event", event: "error", job_id: "vinted-7", stage: "open",
                                          page: "captcha", message: "captcha page" }, { tab: { id: 2 } }, () => {});
  await flush(80);
  await sock.onmessage({ data: JSON.stringify({ type: "steps", steps: { vinted: { label: "Vinted — human step",
                                                                                  kind: "captcha" } } }) });
  await flush(80);
  return x;
}

test("WO56: a CAPTCHA page is held — its own window, titled, read every 10 s, never tidied while the step waits",
     async () => {
  const x = await heldCaptcha();
  try {
    assert.ok(x.st.tabs.has(2), "the job's CAPTCHA page was left open (never closed after its job)");
    const moved = x.calls.filter(([what, o]) => what === "windows.create" && o.tabId === 2).map(([, o]) => o);
    assert.deepEqual(plain(moved), [{ tabId: 2, focused: false, state: "normal" }], "into a window of its own, unfocused");
    const stepWin = x.st.tabs.get(2).windowId;
    assert.notEqual(stepWin, 1, "never the site's window (a job's tab never opens beside it)");
    const reads = x.asked.filter(([id, m]) => id === 2 && m.type === "classify");
    assert.ok(reads.length >= 1 && reads[0][1].title === "Vinted — human step", "the window's title rides each read");
    const pages = x.sock.sent.filter((m) => m.type === "event" && m.event === "step_page");
    assert.ok(pages.length >= 1);
    assert.equal(pages.at(-1).page, "captcha");
    assert.equal(pages.at(-1).held, true);
    assert.equal(pages.at(-1).site, "vinted");
    await x.ev("tidyTabs")(Date.now() + 7 * 60 * MIN, true);      // past the 6 h a plain left page gets
    assert.ok(x.st.tabs.has(2), "a pending step's page is never tidied");
    assert.ok(x.st.tabs.has(1), "the site's idle page stays");
  } finally { x.stop(); }
});

test("WO56: \"show\" brings THAT window to the front, only it; minimized after 5 minutes; closed once it cleared",
     async () => {
  const x = await heldCaptcha();
  try {
    const stepWin = x.st.tabs.get(2).windowId;
    await x.sock.onmessage({ data: JSON.stringify({ type: "show", site: "vinted", ms: 5 * MIN }) });
    await flush(40);
    const focus = x.calls.filter(([what, , o]) => what === "windows.update" && o.focused);
    // WO69: brought up, sized, focused again once it has its size — always that one window
    assert.deepEqual(plain(focus.map(([, id, o]) => [id, o])), [[stepWin, { focused: true, state: "normal" }],
                                                               [stepWin, { focused: true }]]);
    const moved = x.calls.filter(([what, id]) => what === "windows.update" && id !== stepWin);
    assert.deepEqual(moved, [], "no other window is touched");
    assert.equal(x.st.windows.get(1).focused, false, "the site's own window stays where it was");
    // WO69: read 2.5 s after it came up — focused or not, its state, its picture — and reported for the one answer
    let shown = null;
    for (let i = 0; i < 60 && !shown; i++) {
      shown = x.sock.sent.find((m) => m.type === "event" && m.event === "step_shown" && m.site === "vinted");
      if (!shown) await new Promise((r) => setTimeout(r, 100));
    }
    assert.ok(shown, "its window's report");
    assert.equal(shown.fresh, false);
    assert.equal(shown.image_type, "jpeg");
    assert.equal(shown.image_b64, "AAAA");
    assert.ok("focused" in shown && "state" in shown);
    // a job meanwhile opens its tab in the site's own window — never in the step's
    await x.sock.onmessage({ data: JSON.stringify({ type: "job", job: { job_id: "depop-2", site: "depop",
                                                                        mode: "verify", listing_url: "https://www.depop.com/products/x-1/" } }) });
    await flush(60);
    const opened = x.calls.filter(([what]) => what === "tabs.create").map(([, o]) => o);
    assert.ok(opened.length && opened.every((o) => o.windowId !== stepWin));
    const minimized = () => x.calls.some(([what, id, o]) => what === "windows.update" && id === stepWin &&
                                         o.state === "minimized");
    await x.ev("checkSteps")(Date.now() + 5 * MIN + 1000, true);   // its time is over, but she is at it (WO69)
    await flush(20);
    assert.ok(!minimized(), "a window that has her focus is never taken away from her");
    x.st.windows.get(stepWin).focused = false;                      // she moved on
    await x.ev("checkSteps")(Date.now() + 11 * MIN, true);          // past the 5 more minutes: back to hidden
    await flush(20);
    assert.ok(minimized());
    x.page = "form";                                               // the owner solved it: the bridge says it cleared
    await x.sock.onmessage({ data: JSON.stringify({ type: "steps", steps: {} }) });
    await flush(40);
    assert.ok(!x.st.tabs.has(2), "its page is closed, window and all");
    assert.ok(x.st.tabs.has(1), "the site's own window and its idle page stay for the next job");
  } finally { x.stop(); }
});

test("WO56: \"show\" for a step whose page is gone opens the site's page again, in front, for the person there",
     async () => {
  const x = load({ tabs: [], windows: [] });
  try {
    const sock = await connected(x);
    await sock.onmessage({ data: JSON.stringify({ type: "steps", steps: { vinted: { label: "Vinted — human step" } } }) });
    await flush(40);
    const gone = sock.sent.filter((m) => m.type === "event" && m.event === "step_page").at(-1);
    assert.equal(gone.page, "gone");                               // the Python side opens it again by its self-test
    assert.equal(gone.held, false);
    await sock.onmessage({ data: JSON.stringify({ type: "show", site: "vinted", ms: 5 * MIN }) });
    await flush(40);
    const made = x.calls.filter(([what]) => what === "windows.create").map(([, o]) => o);
    assert.deepEqual(plain(made), [{ url: "https://www.vinted.com/items/new", focused: true, state: "normal" }]);
  } finally { x.stop(); }
});

test("WO56: a \"Just a moment\" that passes moves the page on by itself — no reload counted, the job goes on",
     async () => {
  const x = load({ tabs: [{ id: 2, windowId: 1, url: "https://www.vinted.com/items/new", active: true }],
                   windows: [{ id: 1 }] });
  try {
    const sock = await connected(x);
    x.ev("jobs").vinted = { job_id: "vinted-8", site: "vinted", mode: "dry_run", tabId: 2, windowId: 1, clicked: false,
                            delivered: true, decided: false, started: Date.now(), job: { mode: "dry_run", photos: [] } };
    await x.chrome.runtime.onMessage.fire({ type: "event", event: "progress", job_id: "vinted-8", challenge: "waiting",
                                            what: "a security check" }, { tab: { id: 2 } }, () => {});
    await flush(20);
    assert.equal(x.ev("jobs").vinted.extraMs, 120000, "the job gets the 2 minutes it waits");
    await x.chrome.tabs.onUpdated.fire(2, { status: "loading" }, x.st.tabs.get(2));
    await flush(80);
    const j = x.ev("jobs").vinted;
    assert.ok(j && !j.reloads, "a passing check is no reload");
    assert.ok(sock.sent.some((m) => m.type === "event" && m.event === "challenge" && m.state === "cleared"
                              && m.site === "vinted"));
    assert.ok(sock.sent.some((m) => m.type === "event" && m.event === "progress" && m.challenge === "cleared"));
  } finally { x.stop(); }
});

// ---------------------------------------------------------------- WO56b: the reload race (live 2026-11-09 10:32 PM)
// The Thrift Chrome, started for two form checks right after a deploy: its hello and its reload check read the LAST
// session's files hash (onStartup wrote this load's a moment later), it reloaded itself with both jobs just handed, and
// each waited out its 3 minutes ("the form wasn't done in 3 min").

const reloads = (x) => x.calls.filter(([what]) => what === "reload").length;

test("WO56b: at a Chrome start the hello carries THIS load's hash, never the last session's — ours: no reload", async () => {
  const x = load({ local: { loaded_hash: "the-last-session" } });
  try {
    await x.chrome.runtime.onStartup.fire();
    await flush(40);
    // WO70: the hash is real async work (fetch + crypto.subtle): waited for, not read after a fixed number of ticks
    // (a loaded machine needs more than 40 — the full run of 2026-11-26)
    for (let i = 0; i < 100 && x.stores.local.loaded_hash === "the-last-session"; i++) {
      await new Promise((r) => setTimeout(r, 50));
    }
    const mine = x.stores.local.loaded_hash;
    assert.notEqual(mine, "the-last-session", "this load's hash, recorded before anything asks for it");
    const sock = x.sockets.at(-1);
    sock.readyState = 1;
    sock.onopen();
    assert.equal(sock.sent[0].type, "hello");
    assert.equal(sock.sent[0].loaded, mine, "the hello says the files this copy loaded");
    assert.deepEqual(plain(sock.sent[0].holding), [], "and the jobs it holds (none)");
    await sock.onmessage({ data: JSON.stringify({ type: "welcome", ext_hash: mine }) });
    await flush(40);
    assert.equal(reloads(x), 0, "the files the bridge has: never reloaded");
    assert.equal(x.stores.session.noted, true, "a wake of this worker keeps what its load recorded");
  } finally { x.stop(); }
});

test("WO56b: a job handed as the welcome comes holds the reload off — the reload comes once that job is over", async () => {
  // a copy whose load recorded the files before the deploy: it must reload — but never with a job just handed
  const x = load({ local: { loaded_hash: "the-files-before-the-deploy" }, session: { noted: true } });
  try {
    await flush();
    const sock = x.sockets.at(-1);
    sock.readyState = 1;
    sock.onopen();
    assert.equal(sock.sent[0].loaded, "the-files-before-the-deploy");
    const job = { job_id: "vinted-9", site: "vinted", mode: "verify", listing_url: "https://www.vinted.com/items/9" };
    sock.onmessage({ data: JSON.stringify({ type: "job", job }) });                  // not awaited: they come together
    await sock.onmessage({ data: JSON.stringify({ type: "welcome", ext_hash: "the-new-files" }) });
    await flush(60);
    assert.equal(reloads(x), 0, "no reload with a job just handed (it would be lost with it)");
    assert.equal(x.stores.local.reloaded_for ?? null, null, "nor marked as done for these files");
    await x.ev(`finish({ event: "result", job_id: "vinted-9", url: "https://www.vinted.com/items/9" })`);
    await new Promise((r) => setTimeout(r, 1800));
    await flush(40);
    assert.equal(reloads(x), 1, "the job over: it reloads, between jobs");
    assert.equal(x.stores.local.reloaded_for, "the-new-files");
    assert.ok(sock.sent.some((m) => m.type === "event" && m.event === "result" && m.job_id === "vinted-9"),
              "the job's last word went first");
  } finally { x.stop(); }
});

test("WO56b: the poll says the files this copy loaded; told of newer ones it takes no job and reloads", async () => {
  const told = () => ({ ok: false, status: 204, json: async () => ({}),
                        headers: { get: (k) => (k === "X-Thrift-Hash" ? "the-new-files" : null) } });
  const x = load({ local: { loaded_hash: "the-files-before-the-deploy" }, session: { noted: true }, jobsNext: told });
  try {
    await flush();
    await x.ev("poll()");
    await flush(40);
    const asked = x.fetched.filter((f) => f.url.endsWith("/jobs/next"));
    assert.equal(asked.length, 1, "one ask: the answer says it is behind");
    assert.equal(asked[0].headers["X-Thrift-Loaded"], "the-files-before-the-deploy");
    assert.equal(reloads(x), 1, "no job in hand: it reloads at once");
  } finally { x.stop(); }
});

// ---------------------------------------------------------------- WO71: Depop's /manage/ page navigates as it opens
// Live 2026-11-27 8:23 PM: all ten of Depop's relist deletes ended "the page reloaded during the take-down" — the page
// moved on by itself before anything was pressed. Handed to the new page then (as Vinted's take-down is); once its
// Delete listing was pressed, never again (the driver reads the address instead).

const MANAGE = "https://www.depop.com/products/shop-levis-501-cutoff-shorts-1a2b/manage/";

async function depopDelist(pressed) {
  const x = load({ tabs: [{ id: 2, windowId: 1, url: MANAGE, active: true }], windows: [{ id: 1 }] });
  const sock = await connected(x);
  x.ev("jobs").depop = { job_id: "depop-71", site: "depop", mode: "delist", tabId: 2, windowId: 1, clicked: false,
                         delivered: true, decided: false, started: Date.now(), pressed,
                         job: { mode: "delist", listing_url: MANAGE, check_url: MANAGE.replace("manage/", "") } };
  await x.chrome.tabs.onUpdated.fire(2, { status: "loading" }, x.st.tabs.get(2));
  await flush(120);
  return { x, sock };
}

test("WO71: a Depop take-down whose page moved on before anything was pressed is handed to the new page", async () => {
  const { x, sock } = await depopDelist(false);
  try {
    const sent = plain(sock.sent).concat(plain(x.posted));
    assert.ok(!sent.some((m) => m.event === "error" && /reloaded during the take-down/.test(m.message || "")),
              "not ended: nothing was pressed");
    assert.ok(sent.some((m) => m.event === "progress" && /the take-down handed to it again/.test(m.what || "")));
    assert.equal(x.ev("jobs").depop.reloads, 1);
  } finally { x.stop(); }
});

test("WO71: a Depop take-down whose Delete listing was pressed is never handed again", async () => {
  const { x, sock } = await depopDelist(true);
  try {
    const sent = plain(sock.sent).concat(plain(x.posted));
    assert.ok(sent.some((m) => m.event === "error" && m.message === "the page reloaded during the take-down"));
    assert.ok(!sent.some((m) => m.event === "progress" && /handed to it again/.test(m.what || "")));
  } finally { x.stop(); }
});
