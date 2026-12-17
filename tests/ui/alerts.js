// Browser test for change alerts: the alerts screen, filters, read / done / snooze, the keyboard, keeping an ended
// fact, the watch control and its scope, the strip on an entity page, a live alert after a new call, and what
// another person sees. Drives the real UI and checks every write through the API.
//
//   ontosvc demo --db sqlite:///alerts.db --domain temporal --port 8767 &     (a throwaway database: this test edits it)
//   node tests/ui/alerts.js http://127.0.0.1:8767 [screenshot-dir]
//
// Needs Node 18+ and Playwright. It is not part of the pytest run.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8767";
const shots = process.argv[3];
const as = name => ({ "x-ontosvc-actor": encodeURIComponent(name), "content-type": "application/json", "x-onto-sync": "now" });
const get = async (p, who = "George") => (await fetch(base + p, { headers: as(who) })).json();
const post = async (p, body, who = "George") => (await fetch(base + p, { method: "POST", headers: as(who), body: JSON.stringify(body) })).json();
const A = "/ui/team/alerts";
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: shots ? 2 : 1 });
  const page = await ctx.newPage();
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && !/403|404|409/.test(m.text()) && errors.push(m.text()));
  page.on("dialog", d => d.accept());
  const settle = (ms = 700) => page.waitForTimeout(ms);
  const open = async hash => { await page.goto(`${base}/#/${hash}`); await settle(900); };
  const snap = async (name, opts = {}) => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await settle(300); await page.screenshot({ path: `${shots}/${name}.png`, ...opts }); } };
  const count = sel => page.locator(sel).count();

  await page.goto(base);
  await page.evaluate(() => localStorage.setItem("ontosvc.reviewer", "George"));
  await page.reload();
  await settle(1200);

  // ---- the screen -------------------------------------------------------------------------------------
  const first = await get(A);
  check("the demo opens with alerts of all three kinds", first.items.length >= 5 && first.counts.open.contradiction >= 1 && first.counts.open.expiry >= 1 && first.counts.open.change >= 1, JSON.stringify(first.counts));
  check("the navigation shows the unread count", (await page.locator('nav a[href="#/alerts"] .count').innerText()) === String(first.counts.unread));
  await open("alerts");
  check("every open alert is a card", (await count(".alert")) === first.items.length);
  check("each card says why you got it", (await count(".alert .why")) >= first.items.length);
  check("each card shows the words that caused it", (await count(".alert .quote")) === first.items.length);
  check("a changed value shows before and after", (await count(".alert .val.was")) >= 2 && (await count(".alert .val.now")) >= 2);
  if (shots) { await page.setViewportSize({ width: 1440, height: 1560 }); await snap("01-alerts"); await page.setViewportSize({ width: 1440, height: 900 }); }

  await page.click('.seg button:has-text("Contradictions")');
  await settle();
  check("the kind filter narrows the list", (await count(".alert")) === first.counts.open.contradiction && (await count(".alert.k-contradiction")) === first.counts.open.contradiction);
  check("an open contradiction offers to decide it", (await count('.alert a:has-text("Decide which is right")')) === 1);
  await snap("02-contradictions");
  await page.click('.seg button:has-text("All")');
  await settle();

  // ---- read, done, snooze, keyboard -------------------------------------------------------------------
  const changed = page.locator(".alert.k-change").first();
  const cid = await changed.getAttribute("data-alert");
  await changed.locator(".note").click();
  await settle();
  check("opening a card marks it read", (await get(A)).items.find(a => a.id === cid).read === true);
  check("the inbox bell follows", (await get("/ui/team/inbox")).notifications.find(n => n.link === `#/alerts/${cid}`).read === true);
  await changed.locator(".done-btn").click();
  await settle();
  check("Done takes it off the list", (await count(`[data-alert="${cid}"]`)) === 0 && (await get(A, "George")).counts.done === 1);
  await page.keyboard.press("j");
  await page.keyboard.press("j");
  const cur = await page.locator(".alert.current").getAttribute("data-alert");
  await page.keyboard.press("s");
  await settle();
  check("j moves and s snoozes the selected alert", (await get(A + "?state=snoozed")).items.some(a => a.id === cur) && (await count(`[data-alert="${cur}"]`)) === 0);
  await page.click('.seg button:has-text("Snoozed")');
  await settle();
  await page.click('.alert button:has-text("Wake up")');
  await settle();
  check("a snoozed alert can be woken", (await get(A + "?state=snoozed")).items.length === 0);
  await page.click('.seg button:has-text("Done")');
  await settle();
  await page.click('.alert button:has-text("Reopen")');
  await settle();
  check("a done alert can be reopened", (await get(A)).counts.done === 0);
  await page.click('.seg button:has-text("Open")');
  await settle();

  // ---- an ended fact that still holds -------------------------------------------------------------------
  const ended = page.locator('.alert:has(.ev:text-is("Ended"))').first();
  const eid = await ended.getAttribute("data-alert");
  const fid = (await get(A)).items.find(a => a.id === eid).fact_id;
  await ended.locator('button:has-text("It still holds")').click();
  await settle(300);
  await snap("03-still-holds");
  await ended.locator('button:has-text("Keep it current")').click();
  await settle();
  const kept = await get(`/ui/facts/${fid}`);
  check("keeping an ended fact makes it current again, with no end", kept.state === "committed" && kept.valid_to === null && kept.locked === true, JSON.stringify([kept.state, kept.valid_to]));
  check("and the alert is done", (await get(A + "?state=done")).items.some(a => a.id === eid));

  // ---- the watch control ----------------------------------------------------------------------------------
  const accounts = (await get("/ui/entities?q=&limit=200")).items.filter(e => e.class === "account");
  const mine = new Set((await get(A + "/watches")).map(w => w.target_id));
  const fresh = accounts.find(e => !mine.has(e.id));
  await open(`entities/${fresh.id}`);
  check("an entity nobody watches offers Watch", (await page.locator(".btn.watch").innerText()).trim() === "Watch");
  await page.click(".btn.watch");
  await settle();
  check("one click starts watching and opens the choices", (await count(".watch-pop")) === 1 && (await get(A + "/watches")).some(w => w.target_id === fresh.id && w.scope === "all"));
  await page.click('.watch-scope label:has-text("Key details only")');
  await settle();
  check("the watch can be narrowed to key details", (await get(A + "/watches")).find(w => w.target_id === fresh.id).scope === "key");
  await page.click('.watch-scope label:has-text("Only what I pick")');
  await settle();
  check("or to chosen details", (await count(".watch-props input")) >= 2 && (await get(A + "/watches")).find(w => w.target_id === fresh.id).scope === "custom");
  await snap("04-watch");
  await page.click('.watch-scope label:has-text("Every change")');
  await settle();

  // ---- live: a new call about a watched account ---------------------------------------------------------------
  const before = (await get(A)).counts.open.all;
  const doc = await post("/documents", { format: "transcript_json", ref: "ui-alerts-1", title: `Call with ${fresh.name}`,
    content: { id: "ui-alerts-1", date: new Date().toISOString().slice(0, 10), title: `Call with ${fresh.name}`, turns: [{ speaker: "Dana Agent", role: "agent", text: `${fresh.name} has 4321 seats.` }] } });
  const run = await post("/runs/population", { doc_ids: [doc.id || doc.doc_id], wait: true });
  check("a new call is read", run.status === "done", JSON.stringify(run).slice(0, 200));
  await page.waitForSelector('.toast:has-text("New alert")', { timeout: 15000 }).catch(() => {});
  check("a toast announces the new alert without a reload", (await count('.toast:has-text("4321")')) === 1);
  check("the entity page lists it", (await count(".alert-strip")) === 1 && (await page.locator(".alert-strip").innerText()).includes("4321"));
  check("the count went up by one", (await get(A)).counts.open.all === before + 1);
  await snap("05-entity");
  if (!(await count(".watch-pop"))) { await page.click(".btn.watch"); await settle(300); }
  await page.click('.watch-pop button:has-text("Stop watching")');
  await settle();
  check("Stop watching removes the watch", !(await get(A + "/watches")).some(w => w.target_id === fresh.id));

  // ---- a class, from the ontology -------------------------------------------------------------------------
  const g = await get("/ui/graph");
  const plan = g.classes.find(c => c.label === "plan");
  await open(`ontology/${plan.id}`);
  await page.click(".btn.watch");
  await settle();
  check("a class can be watched", (await get(A + "/watches")).some(w => w.target_id === plan.id && w.target_kind === "class"));
  await page.keyboard.press("Escape");

  // ---- the side panel ----------------------------------------------------------------------------------------
  await open("alerts");
  check("the watch list shows what I watch", (await count(".watch-list li")) === (await get(A + "/watches")).length);
  await page.locator(".prefs input[type=checkbox]").nth(2).click();
  await settle();
  check("a preference is saved", (await get(A + "/prefs")).owned === false);
  await page.selectOption(".prefs select", "3");
  await settle();
  check("and so is the notice period", (await get(A + "/prefs")).soon_days === 3);
  await page.locator(`.watch-list li:has-text("plan") .x`).click();
  await settle();
  check("a watch can be removed from the list", !(await get(A + "/watches")).some(w => w.target_id === plan.id));

  // ---- from the inbox, and as someone else ---------------------------------------------------------------------
  await open("inbox");
  const link = page.locator('.notes a[href^="#/alerts/"]').first();
  const target = (await link.getAttribute("href")).split("/").pop();
  await link.click();
  await settle(900);
  check("a notification opens its alert, selected", (await page.locator(".alert.current").getAttribute("data-alert")) === target);
  await page.selectOption(".rail .foot select", "Maria Keller");
  await settle(1500);
  await open("alerts");
  const maria = await get(A, "Maria Keller");
  check("another person sees her own alerts", (await count(".alert")) === maria.items.length && maria.items.length > 0);
  check("with her own reasons", (await page.locator(".alert .why").allInnerTexts()).some(t => /You own/.test(t)));
  await snap("06-owner");

  // ---- dark -------------------------------------------------------------------------------------------------------
  if (shots) {
    await page.selectOption(".rail .foot select", "George");
    await page.emulateMedia({ colorScheme: "dark" });
    await open("alerts");
    await page.setViewportSize({ width: 1440, height: 1200 });
    await snap("07-dark");
  }
  check("no errors in the browser console", errors.length === 0, errors.join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
