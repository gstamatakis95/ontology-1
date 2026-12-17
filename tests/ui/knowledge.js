// Browser test for entity summaries, possible duplicates and out-of-date facts in the workbench.
// Drives the real UI against the planted scenario and checks every write through the API.
//
//   ontosvc demo --db sqlite:///kn.db --domain knowledge --port 8766 &     (throwaway database: this test edits it)
//   node tests/ui/knowledge.js http://127.0.0.1:8766 [screenshot-dir]
//
// Needs Node 18+ and Playwright. It is not part of the pytest run.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8766";
const shots = process.argv[3];
// "x-onto-sync: now" asks for a read that has caught up with every write so far. It only matters when the reads
// come from Elasticsearch (eventually consistent); the browser itself gets the same through a cookie.
const get = async p => (await fetch(base + p, { headers: { "x-onto-sync": "now" } })).json();
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: shots ? 2 : 1 });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && errors.push(m.text()));
  const open = async hash => { await page.goto(`${base}/#/${hash}`); await page.waitForTimeout(800); };
  const snap = async name => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await page.waitForTimeout(250); await page.screenshot({ path: `${shots}/${name}.png` }); } };
  const settle = () => page.waitForTimeout(700);
  const ent = async name => (await get(`/entities?q=${encodeURIComponent(name)}`)).find(e => e.name === name);

  // ---- summary on the entity page ----
  const globex = await ent("Globex");
  await open(`entities/${globex.id}`);
  await page.waitForSelector(".summary");
  const s0 = await get(`/entities/${globex.id}/summary`);
  check("summary shows every sentence", (await page.locator(".summary button[aria-expanded]").count()) === s0.sentences.length, `${s0.sentences.length}`);
  check("summary shows the proof count", (await page.textContent(".summary")).includes(`${s0.proof_count} supporting passages`));
  check("an ended fact is told as history", (await page.textContent(".summary")).includes("Earlier: Globex integrates with Slack (until 2026-06-01)."));
  await page.locator(".summary button[aria-expanded]", { hasText: "integrates with Teams" }).click();
  await settle();
  check("a sentence opens its quotes", (await page.locator(".summary .quote").first().textContent()).includes("We moved from Slack to Teams last month."));
  await snap("01-summary");
  await page.locator(".summary .quote").first().click();
  await settle();
  check("a quote opens the source at that passage", (await page.textContent("body")).includes("Call of 2026-06-01"));
  await snap("02-summary-source");
  await page.keyboard.press("Escape");

  // ---- what the agents did on their own, with undo ----
  check("agent actions are listed", (await page.textContent("body")).includes("Done by the agents") && (await page.textContent("body")).includes("replaced by Teams"));
  const links0 = await get(`/contradictions?entity_id=${globex.id}`);
  await page.locator("section", { hasText: "Done by the agents" }).locator(".row", { hasText: "integrates with Slack" }).getByRole("button", { name: "Undo" }).click();
  await settle();
  const links1 = await get(`/contradictions?entity_id=${globex.id}`);
  const slack = (await get(`/entities/${globex.id}`)).assertions.find(a => a.object === "Slack");
  check("undo makes the fact current again and locks it", links1.length === links0.length - 1 && slack.status === "committed" && !slack.valid_to && slack.locked);
  check("the summary is rewritten after the undo", (await get(`/entities/${globex.id}/summary`)).text.includes("Globex integrates with Slack and Teams."));

  // ---- a person's own wording ----
  await page.locator(".summary").getByRole("button", { name: "Edit" }).click();
  await page.fill(".summary textarea", "Globex is our reference customer in the Nordics.");
  await page.locator(".summary").getByRole("button", { name: "Save" }).click();
  await settle();
  const mine = await get(`/entities/${globex.id}/summary`);
  check("a hand-written summary is saved and locked", mine.locked && mine.origin === "human" && mine.text.startsWith("Globex is our reference"));
  check("the page says who wrote it", (await page.textContent(".summary")).includes("Written by"));
  await snap("03-summary-own-words");
  await page.locator(".summary").getByRole("button", { name: "Use generated" }).click();
  await settle();
  check("it can be handed back to the agents", !(await get(`/entities/${globex.id}/summary`)).locked);

  // ---- merged by the agents, with the evidence, and undo ----
  const acme = await ent("Acme Corporation") || await ent("Acme Corp");
  await open(`entities/${acme.id}`);
  check("an automatic merge is shown on the entity", (await page.textContent("body")).includes("Merged Acme Corp into Acme Corporation") || (await page.textContent("body")).includes("Merged Acme Corporation into Acme Corp"));
  await snap("04-merged-by-agents");
  const n0 = (await get("/entities")).length;
  await page.locator("section", { hasText: "Done by the agents" }).getByRole("button", { name: "Undo" }).first().click();
  await settle();
  check("undoing a merge brings the entity back", (await get("/entities")).length === n0 + 1);
  check("and the pair is not suggested again", !(await get("/resolution/candidates")).some(c => c.names.includes("Acme Corp") && c.names.includes("Acme Corporation")));

  // ---- review queue: possible duplicates ----
  await open("review?tab=doubts&kind=duplicate");
  await page.waitForSelector(".panel");
  const body = await page.textContent("body");
  check("duplicate items show both names and the evidence", body.includes("Dana Rahimi") && body.includes("D. Rahimi") && body.includes("Names: initial") && body.includes("works for Globex"));
  check("evidence against is shown", body.includes("Against:") && body.includes("different values of subscribes to"));
  await snap("05-possible-duplicates");
  await page.locator(".panel", { hasText: "D. Rahimi" }).getByRole("button", { name: "Same, merge them" }).click();
  await settle();
  const dana = await ent("Dana Rahimi");
  check("accepting merges the two", dana.aliases.includes("D. Rahimi") && !(await ent("D. Rahimi")));
  await page.locator(".panel", { hasText: "Northwind" }).getByRole("button", { name: "Different, keep apart" }).click();
  await settle();
  check("rejecting keeps them apart for good", !!(await ent("Northwind Ltd")) && !!(await ent("Northwind Limited")) && (await get("/resolution/candidates")).filter(c => c.names.includes("Northwind Ltd")).length === 0);

  // ---- review queue: possibly out of date ----
  await open("review?tab=doubts&kind=contradiction");
  await page.waitForSelector(".panel");
  const b2 = await page.textContent("body");
  check("contradiction items show both facts and why the agents held back", b2.includes("switched from Jira to Zendesk") && b2.includes("confirmed by a person") && b2.includes("cannot be ordered in time"));
  await snap("06-possibly-out-of-date");
  const nw = await ent("Northwind Ltd");
  const jira = p => p.assertions.find(a => a.object === "Jira" && a.property === "integrates with");
  await page.locator(".panel", { hasText: "Jira" }).locator("input[type=date]").fill("2026-07-15");
  await page.locator(".panel", { hasText: "Jira" }).getByRole("button", { name: "End the older fact" }).click();
  await settle();
  const j = jira(await get(`/entities/${nw.id}`));
  check("ending the older fact keeps it as history at the chosen date", j.status === "superseded" && j.valid_to === "2026-07-15");
  await page.locator(".panel", { hasText: "Bulk Export" }).getByRole("button", { name: "Both still hold" }).click();
  await settle();
  check("the queue is empty afterwards", (await get("/ui/queue")).total === 0);
  const again = await (await fetch(base + "/knowledge/run", { method: "POST" })).json();
  check("a new run raises nothing that was decided", !again.resolution.merged && !again.resolution.suggested && !again.contradiction.retired && !again.contradiction.asked, JSON.stringify(again));

  check("no errors in the browser console", errors.length === 0, errors.join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
