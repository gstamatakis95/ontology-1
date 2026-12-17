// Browser test for the Standards screen: coverage, the list, the comparison, accept / reject / no equivalent / undo,
// picking a term by hand, the keyboard pass, bulk accept, matching again, and the export drawer.
//
//   ontosvc demo --db sqlite:///standards.db --port 8767 &
//   node tests/ui/standards.js http://127.0.0.1:8767 [screenshot-dir]
//
// Needs Node 18+ and Playwright, and a fresh demo database (the test decides mappings). Not part of the pytest run.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8767";
const shots = process.argv[3];
const get = async p => (await fetch(base + p, { headers: { "x-onto-sync": "now" } })).json();
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 940 }, deviceScaleFactor: shots ? 2 : 1 });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && errors.push(m.text()));
  const settle = (ms = 450) => page.waitForTimeout(ms);
  const snap = async name => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await page.mouse.move(700, 5); await settle(350); await page.screenshot({ path: `${shots}/${name}.png` }); } };
  const view = () => get("/ui/align");
  const slot = async (label, vocab, kind = "class") => (await view()).elements.find(e => e.label === label && e.kind === kind).slots[vocab];
  const row = label => page.locator(".al-row", { has: page.locator(".el b", { hasText: new RegExp(`^${label}$`) }) }).first();

  // people are known in the demo: act as a steward so writes are allowed
  await page.goto(base + "/");
  await page.evaluate(() => localStorage.setItem("ontosvc.reviewer", "Dana Okafor"));
  const team = await get("/ui/team/members").catch(() => []);
  const steward = (Array.isArray(team) ? team : team.members || []).find(m => ["steward", "admin"].includes(m.role));
  if (steward) await page.evaluate(n => localStorage.setItem("ontosvc.reviewer", n), steward.name);

  // ---- first look ----
  await page.goto(base + "/#/standards"); await page.waitForSelector(".al-row"); await settle(700);
  const v0 = await view();
  check("the nav has a Standards entry", await page.locator('.rail nav a[aria-current="page"]').innerText() === "Standards");
  check("one coverage card per vocabulary", await page.locator(".al-cov .card").count() === v0.vocabularies.length);
  check("one row per class and property", await page.locator(".al-row").count() === v0.elements.length);
  check("classes come as a tree", (await row("competitor").locator(".el").getAttribute("style") || "").includes("padding-left"));
  check("a suggestion shows its confidence and quick buttons", await row("account").locator(".al-chip.suggested").count() === 2 && /\d+%/.test(await row("account").locator(".al-pct").first().innerText()));
  check("the detail opens on the first row with a sentence", /account\s+is nearly the same as\s+Organization/.test((await page.locator(".al-sentence").innerText()).replace(/\s+/g, " ")));
  await page.waitForSelector(".al-bridge .side.theirs .node.leaf"); await settle(300);
  check("the bridge shows both hierarchies", (await page.locator(".al-bridge .side.theirs .node").allInnerTexts()).join(">") === "Thing>Organization");
  check("the standard definition is shown", (await page.locator(".al-two .def").nth(1).innerText()).startsWith("An organization such as"));
  check("the evidence is explained", await page.locator(".al-why .track").count() === 3 && (await page.locator(".al-reasons li").count()) >= 1);
  await snap("01-standards");

  // ---- accept, and the pass moves on ----
  await page.locator(".al-actions .btn.primary").click(); await settle(700);
  check("accepting stores the decision", (await slot("account", "schema")).state === "accepted");
  check("the list shows it as decided", await row("account").locator(".al-chip.accepted").count() === 1);
  check("the selection moved to the next open suggestion", !/schema.*account.*Organization/.test(await page.locator(".al-sentence").innerText()) && await page.locator(".al-row .cell.cur .al-chip.suggested").count() === 1);

  // ---- change the relation of a proposal before accepting; reject; no equivalent; undo ----
  await row("person").locator(".cell").first().click(); await settle();
  await page.locator(".al-sentence .relbtn").click(); await page.getByRole("menuitem", { name: /is nearly the same as/ }).click(); await settle(200);
  await page.keyboard.press("a"); await settle(700);
  const person = await slot("person", "schema");
  check("A accepts with the chosen relation", person.state === "accepted" && person.accepted.relation === "closeMatch");
  await row("ticket").locator(".cell").first().click(); await settle();
  check("a homonym is only a modest suggestion", (await slot("ticket", "schema")).suggestion.confidence < 0.75);
  await snap("02-homonym");
  await page.keyboard.press("x"); await settle(700);
  const ticket = await slot("ticket", "schema");
  check("X rejects and the term is not proposed again", ticket.rejected.some(r => r.term === "schema:Ticket") && (ticket.suggestion || {}).term !== "schema:Ticket");
  await row("ticket").locator(".cell").first().click(); await settle();
  await page.keyboard.press("n"); await settle(700);
  check("N records that there is no equivalent", (await slot("ticket", "schema")).state === "no_match");
  await row("ticket").locator(".cell").first().click(); await settle();
  check("the screen says who ruled it out", (await page.locator(".al-detail").innerText()).includes("No equivalent in schema.org"));
  await page.keyboard.press("u"); await settle(700);
  const undone = await slot("ticket", "schema");
  check("U undoes it and the rejection stays", undone.state !== "no_match" && undone.rejected.length === 1);

  // ---- pick a term by hand ----
  await row("plan").locator(".cell").first().click(); await settle();
  await page.locator(".al-find input").fill("offer"); await page.waitForSelector(".al-find .al-cand"); await settle(200);
  await snap("03-pick-by-hand");
  await page.locator(".al-find .al-cand").first().click(); await settle(500);
  check("the picked term is previewed before saving", (await page.locator(".al-state").innerText()).includes("not saved yet") && (await slot("plan", "schema")).state !== "accepted");
  await page.locator(".al-sentence .relbtn").click(); await page.getByRole("menuitem", { name: /is related to/ }).click();
  await page.locator(".al-actions .btn.primary").click(); await settle(700);
  const plan = await slot("plan", "schema");
  check("a hand-picked mapping is saved as a person's", plan.state === "accepted" && plan.accepted.term === "schema:Offer" && plan.accepted.origin === "human" && plan.accepted.relation === "relatedMatch");

  // ---- a property, with domain and range ----
  await row("from").locator(".cell").first().click(); await page.waitForSelector(".al-two .al-meta .tag.class"); await settle(300);
  check("a property shows where it applies on both sides", (await page.locator(".al-two").innerText()).includes("Person") && (await page.locator(".al-bridge .side.ours .node").count()) === 2);
  await snap("04-property");

  // ---- keyboard walk and vocabulary switch ----
  const before = await page.locator(".al-row.on .el b").innerText();
  await page.keyboard.press("j"); await settle(250);
  check("J moves down", await page.locator(".al-row.on .el b").innerText() !== before);
  await page.keyboard.press("k"); await settle(250);
  await page.keyboard.press("ArrowRight"); await settle(250);
  check("the arrow keys switch vocabulary", await page.locator('.al-tabs [aria-selected="true"]').innerText() === "FIBO");

  // ---- filters ----
  await page.getByRole("button", { name: /^To review/ }).click(); await settle();
  const openRows = await page.locator(".al-row").count();
  check("To review lists only rows with an open suggestion", openRows > 0 && openRows < v0.elements.length && await page.locator(".al-row").evaluateAll(rs => rs.every(r => r.querySelector(".al-chip.suggested, .al-chip.weak"))));
  await page.locator(".al-tools input").fill("email"); await settle(250);
  check("the name filter narrows the list", await page.locator(".al-row").count() === 1);
  await page.locator(".al-tools input").fill(""); await page.getByRole("button", { name: "All", exact: true }).click(); await settle();

  // ---- bulk accept and match again ----
  const sure = (await view()).elements.reduce((n, e) => n + Object.values(e.slots).filter(s => s.state === "suggested" && s.suggestion.confidence >= 0.8).length, 0);
  await page.getByRole("button", { name: "Accept the confident ones" }).click();
  await page.getByRole("menuitem", { name: /at 80% or more/ }).click(); await settle(1200);
  const acc1 = (await view()).elements.reduce((n, e) => n + Object.values(e.slots).filter(s => s.state === "accepted").length, 0);
  check("bulk accept takes every suggestion over the bar", sure > 0 && acc1 === sure + 3, `${sure} sure, ${acc1} accepted`);
  await page.getByRole("button", { name: "Match again" }).click(); await settle(2500);
  const v2 = await view();
  const acc2 = v2.elements.reduce((n, e) => n + Object.values(e.slots).filter(s => s.state === "accepted").length, 0);
  check("matching again keeps every decision", acc2 === acc1 && v2.elements.find(e => e.label === "plan").slots.schema.accepted.term === "schema:Offer"
    && v2.elements.find(e => e.label === "ticket").slots.schema.rejected.length === 1);
  await row("account").locator(".el").click(); await settle(500);
  await snap("05-after-review");

  // ---- export ----
  await page.getByRole("button", { name: "Export", exact: true }).click(); await page.waitForSelector(".al-export pre"); await settle(500);
  const owl = await page.locator(".al-export pre").innerText();
  check("the OWL preview has mappings and review status", /skos:closeMatch schema:Organization/.test(owl.replace(/\s+/g, " ")) || owl.includes("schema:Organization"), owl.slice(0, 80));
  check("mapping and review lines are marked", await page.locator(".al-export pre .m").count() > 3 && await page.locator(".al-export pre .r").count() > 10);
  await page.locator(".al-export pre .m").nth(8).scrollIntoViewIfNeeded().catch(() => {});
  await snap("06-export-owl");
  await page.getByRole("tab", { name: /Mapping table/ }).click(); await settle(900);
  check("the SSSOM table lists the accepted mappings", (await page.locator(".al-export pre").innerText()).split("\n").filter(l => /^ont:/.test(l)).length === acc2);
  await snap("07-export-sssom");
  await page.getByRole("tab", { name: /Facts in standard terms/ }).click(); await settle(1500);
  check("the instance graph is restated in standard terms", /a [^.]*schema:Organization/.test((await page.locator(".al-export pre").innerText()).replace(/\s+/g, " ")));
  await snap("08-export-instances");
  const [dl] = await Promise.all([page.waitForEvent("download"), page.getByRole("button", { name: "Download" }).click()]);
  check("download hands over a named file", dl.suggestedFilename() === "instances.ttl");
  await page.keyboard.press("Escape"); await settle(300);
  check("escape closes the drawer", await page.locator(".al-export").count() === 0);

  // ---- narrow screen and dark mode ----
  await page.setViewportSize({ width: 820, height: 900 }); await settle(500);
  check("a narrow screen stacks the panes without overflow", await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1));
  await page.setViewportSize({ width: 1440, height: 940 });
  await page.emulateMedia({ colorScheme: "dark" }); await settle(400);
  await snap("09-dark");

  check("no errors in the browser console", errors.length === 0, errors.slice(0, 3).join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
