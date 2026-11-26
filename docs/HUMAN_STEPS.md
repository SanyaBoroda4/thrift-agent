# Human steps in one minute (WO56)

Since WO54 only four things wait for a person: her **price**, a **size** no photo shows (both Telegram buttons), and —
on the sites — a **password or sign-in code** and a **real CAPTCHA**. The agent never solves a CAPTCHA, never uses a
solving service and never types a password. When a site wants a person, you do it in one minute from your PC or
phone, on the Mac's screen, and the agent carries on.

## What counts as a human step
Exactly these:
- a sign-in that needs a password;
- a one-time code (SMS, email, app);
- a real CAPTCHA;
- a "verify you are human" page that **doesn't clear by itself** within 2 minutes and on one retry 15 minutes later
  (Cloudflare's "Just a moment…" usually clears by itself — then you hear nothing at all);
- a site's own "confirm it's you" (identity or phone check).

Everything else the agent decides by itself.

## When one comes
1. The private chat gets ONE message with a screenshot of the page and two buttons, **[🖥 Show on the Mac] [Later]**,
   for example:
   > 🔐 Vinted wants you to sign in (screenshot), since 6:09 PM. Nothing is on the Mac's screen until you tap Show.
   > Held up there: 1 take-down (sold elsewhere — still for sale there), 3 items waiting to post. Connect to the Mac's
   > screen (Screen Sharing, 100.109.116.57), tap Show (or reply show) and type the password or code yourself on the
   > Mac's screen — the agent never types it. Depop and Poshmark keep posting meanwhile.

   **Nothing is on the Mac's screen until you tap Show** (WO69: on 2026-11-26 the owner looked at the Mac and found no
   window — that is by design: the agent's windows stay out of her way until asked for).
2. Connect to the Mac's screen (VNC viewer → `100.109.116.57`, see the setup below).
3. Tap **Show on the Mac** (or reply **show**): every site waiting comes up on the Mac's screen at once — full size,
   or side by side when two wait — each in its own browser, titled "Vinted — sign in here" / "Poshmark — sign in
   here". A page that was lost (a restart, the quiet hours) is opened fresh at the site's sign-in.
4. Within about a minute ONE reply says what is really on the screen, with a picture: "✓ Poshmark and Vinted are open
   on the Mac's screen now, side by side — sign in on both." — or plainly why not (the Mac's lid is closed, its
   screen is locked, the quiet hours, a window that didn't come up: tap Show again).
5. Type the password or code yourself (codes go to your email or phone). That's all — the agent checks the pages and
   says "✅ Vinted back — posting resumed" per site; the site's backlog then goes first-things-first (take-downs,
   then new listings and price drops) and ONE line says when it is through. ("done" is accepted, never needed.)
6. **Later** snoozes the reminders for 12 hours. Otherwise ONE reminder (naming every site waiting and what each holds
   up, with the same buttons) comes every 12 hours, and once at 2:05 PM after the quiet hours — never more.

The page is held meanwhile: the agent's Chrome doesn't quit or tidy it away, and every other site keeps posting.

**In the quiet hours** (8:30 AM – 2:00 PM) nothing of the agent runs on the Mac. Tap Show anyway: within 2 minutes the
answer comes — "Quiet hours until 2:00 PM. Reply **signin now** to open just the sign-in windows now (nothing else
runs), or I'll open them at 2:00 PM." — with a **[🔑 Sign in now]** button. "signin now" starts only Poshmark's and the
agent Chrome's sign-in windows (no posting, no sweeps, no other message); once every sign-in is done they close again
until 2:00 PM (after 30 minutes without a sign-in too). "quiet now" closes them at once.

**When Google Chrome updates itself, the agent's browsers may be signed out** (WO69, live: Chrome 157 → 158 on Sun
Nov 23 5:39 PM; at each agent browser's first start under 158 Chrome couldn't decrypt what it had stored and dropped
every cookie — Vinted and Depop signed out Sun 5:49 PM, Poshmark Wed 5:45 PM). The step's message then says "Likely
cause: Google Chrome updated itself …" — tap Show and sign in, that's all. Likewise after changing a site's password
(it signs out every other device, the agent's two browsers included).

**When the Thrift Chrome loses the agent's extension** (live Wed Nov 25: Chrome rebuilt its extension list without
it), Depop and Vinted can't post or show a sign-in; the private chat says so ("🧩 The Thrift Chrome lost the agent's
extension …", also the answer to Show and `thrift doctor`). One step on the Mac: open the Thrift Chrome (its Dock
icon, ⌘N) → `chrome://extensions` → **Developer mode** on → **Load unpacked** → ⌘⇧G → `~/thrift-agent/ext` → Select.
Its saved token comes back with it (same folder, same id); the agent sees it within a minute.

## The one-time setup

### 1. On her Mac (yours to do — Claude Code never changes system settings)
Remote Management is already on: System Settings says "Screen Sharing … is currently being controlled by the Remote
Management service". So use Remote Management, not Screen Sharing:
1. System Settings → General → Sharing → ⓘ next to **Remote Management**.
2. Allow her user (`tatiana_sorokina`) with **Observe** and **Control**.
3. **Computer Settings…** → **VNC viewers may control screen with password** → a strong password (keep it in your
   password manager).

What the Mac shows now (read-only check, 2026-11-09 8:50 PM):
- Remote Management's agent (ARDAgent) runs; port 5900 listens; the Tailscale address `100.109.116.57:5900` answers
  (from the Mac and from the PC).
- **No user has Remote Management privileges yet** (step 2 above is needed).
- The VNC password setting can't be read without admin rights — set it in step 3.
- Nothing of the agent's turned it on: no file or commit of ours touches it. Its settings file was last changed on
  Oct 4, 1:04 AM (`allowInsecureDH = 1`, the key System Settings writes for VNC viewers) — a hand step that night.

### 2. On the PC
1. Install a VNC viewer (e.g. **RealVNC Viewer**).
2. With Tailscale on, connect to **100.109.116.57**.
3. Log in with the VNC password from step 1.3. Test once: you should see her screen. Close it again — don't click
   anything there unless a step waits.

### 3. Optional, on your iPhone
The **Tailscale** app (the same account) and a VNC viewer app (e.g. RealVNC Viewer) with the address 100.109.116.57.

## Good to know
- VNC shows her whole screen: connect only when a step waits, and tell her it's you.
- The agent logs every human step (`thrift doctor` shows one waiting; the event `human_step` keeps site, page, when,
  how long until it cleared, whether a person was needed). A site that asks more than once a day gets looked into.
- The sites' trust lives in the agent Chrome's profile (cookies are kept across its restarts; only the last session's
  open pages are set aside).
