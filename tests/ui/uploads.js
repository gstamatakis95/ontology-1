// Browser test for adding sources by hand: files dragged onto the window, the tray that reports progress,
// what lands on the Sources page, a file that cannot be read, a file dropped twice, removing a source.
//
//   ontosvc demo --db sqlite:///drop.db --port 8767 &
//   node tests/ui/uploads.js http://127.0.0.1:8767 [screenshot-dir]
//
// Uses the sample files in data/samples/drop. Needs Node 18+ and Playwright. Not part of the pytest run.
// The test changes data: run it against a fresh demo database.
const { chromium } = require("playwright");
const fs = require("fs");
const path = require("path");

const base = process.argv[2] || "http://127.0.0.1:8767";
const shots = process.argv[3];
const dir = path.join(__dirname, "..", "..", "data", "samples", "drop");
const get = async p => (await fetch(base + p, { headers: { "x-onto-sync": "now" } })).json();
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1440, height: 900 }, deviceScaleFactor: shots ? 2 : 1 });
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && !/415|413|status of 4/.test(m.text()) && errors.push(m.text()));
  const settle = (ms = 400) => page.waitForTimeout(ms);
  const snap = async name => { if (shots) { fs.mkdirSync(shots, { recursive: true }); await settle(300); await page.screenshot({ path: `${shots}/${name}.png` }); } };
  const text = sel => page.locator(sel).first().innerText();

  // A drag from the desktop, as the page sees it: a DataTransfer that carries File objects.
  const transfer = names => page.evaluateHandle(files => {
    const dt = new DataTransfer();
    for (const f of files) dt.items.add(new File([Uint8Array.from(atob(f.b64), c => c.charCodeAt(0))], f.name, { lastModified: Date.parse("2026-11-30T10:00:00Z") }));
    return dt;
  }, names.map(n => typeof n === "string" ? { name: n, b64: fs.readFileSync(path.join(dir, n)).toString("base64") } : n));
  const dragOver = async names => { const dt = await transfer(names); await page.dispatchEvent("body", "dragenter", { dataTransfer: dt }); await page.dispatchEvent("body", "dragover", { dataTransfer: dt }); return dt; };
  const drop = async names => { const dt = await dragOver(names); await page.dispatchEvent("body", "drop", { dataTransfer: dt }); };
  const allDone = () => page.waitForFunction(() => { const rows = [...document.querySelectorAll(".tray .up")]; return rows.length && rows.every(r => r.dataset.state !== "run"); }, null, { timeout: 60000 });

  const before = await get("/ui/summary");
  const people = await get("/ui/team/members");
  const me = (people.find(m => m.role === "steward") || people[0] || {}).name;
  if (me) await page.addInitScript(n => localStorage.setItem("ontosvc.reviewer", n), me);
  await page.goto(`${base}/#/sources`);
  await page.waitForSelector("table.list tbody tr");
  check("the Sources page says files can be dropped and offers a button", (await text(".dropzone")).includes("Drop files anywhere") && await page.locator("button:has-text('Add files')").count() === 1);
  check("nothing is shown as being added before a file arrives", await page.locator(".tray").count() === 0 && await page.locator(".droplayer").count() === 0);

  // ---- dragging over the window ----
  await dragOver(["northwind-account-review.pdf"]);
  await page.waitForSelector(".droplayer");
  check("dragging files over the window shows where to drop and what is read", (await text(".droplayer")).includes("Drop to add as sources") && (await text(".droplayer")).includes(".pdf"));
  await snap("01-drag-over");
  await page.dispatchEvent("body", "dragleave", { dataTransfer: await transfer(["northwind-account-review.pdf"]) });
  await settle(150);
  check("leaving without dropping adds nothing", await page.locator(".droplayer").count() === 0 && await page.locator(".tray").count() === 0);
  // dragging text (not files) is none of our business
  await page.dispatchEvent("body", "dragenter", { dataTransfer: await page.evaluateHandle(() => { const d = new DataTransfer(); d.setData("text/plain", "hello"); return d; }) });
  check("dragging text does not open the drop layer", await page.locator(".droplayer").count() === 0);

  // ---- progress, drawn from held-back answers so each stage can be seen ----
  let stage = "reading";
  await page.route("**/ui/uploads?*", async route => {
    if (route.request().method() !== "GET") return route.continue();
    const res = await route.fetch().catch(() => null); if (!res) return; const body = await res.json();
    if (stage) body.items = body.items.map((u, k) => ({ ...u, status: "running", stage: ["reading", "schema", "facts", "linking"][Math.min(3, ["reading", "schema", "facts"].indexOf(stage) + (k === 0 ? 1 : 0))], facts: null, entities: null, error: null, finished_at: null }));
    await route.fulfill({ response: res, json: body }).catch(() => {});
  });
  await drop(["northwind-account-review.pdf", "copperfield-onboarding.docx", "halcyon-freight-call.txt"]);
  await page.waitForSelector(".tray .up[data-state=run] .steps");
  await settle(900);
  const steps = await page.locator(".tray .up .steps").first().getAttribute("aria-valuenow");
  check("each file in the tray shows the stage it is at", await page.locator(".tray .up").count() === 3 && +steps >= 1 && /Reading the file|Looking for new classes/.test(await text(".tray")), `step ${steps}`);
  check("the tray counts what is still being added", (await text(".tray header")).includes("Adding 3 files"));
  stage = "schema"; await settle(1000);
  check("the stage moves on without a reload", /Looking for new classes and properties|Extracting facts/.test(await text(".tray")));
  stage = "facts"; await settle(1000);
  await snap("02-progress");
  stage = ""; await allDone();
  await page.unroute("**/ui/uploads?*");

  // ---- the result ----
  await settle(1800);
  const tray = await text(".tray");
  check("every file ends with what was found in it", (tray.match(/\d+ facts? about \d+ entit/g) || []).length === 3 && (await text(".tray header")).includes("3 files added"), tray.replace(/\n/g, " | "));
  const after = await get("/ui/summary");
  check("the new sources and their facts are in the knowledge base at once", after.counts.documents === before.counts.documents + 3 && after.counts.entities > before.counts.entities);
  const list = await text("table.list >> nth=-1");
  check("the Sources list reloads by itself and names the kind of file", list.includes("Northwind Robotics account review") && list.includes("PDF") && list.includes("Call transcript (Text)"), list.slice(0, 300));
  const recent = await text(".recent-uploads");
  check("the page lists what was added by hand, by whom", recent.includes("Northwind Robotics account review") && recent.includes("copperfield-onboarding.docx") && /fact/.test(recent));
  await snap("03-added");

  // ---- reading the source that came out of a PDF ----
  await page.locator(".tray .up a:has-text('northwind-account-review.pdf')").click();
  await page.waitForSelector(".reader h2");
  const reader = await text(".reader");
  check("the PDF reads as a document: headings, paragraphs, a table", await page.locator(".reader h2").count() >= 3 && await page.locator(".reader table tr").count() === 4 && reader.includes("Northwind Robotics relies on Smart Routing."));
  check("facts are marked in the text of the PDF", await page.locator(".reader mark").count() >= 5 && await page.locator(".margin .mfact").count() >= 5);
  check("the page says who added the file and how it was dated", /Added by .+ as northwind-account-review\.pdf, 1 page/.test(await text(".page-head")) && (await text(".page-head")).includes("Dated by the file itself"));
  await page.locator(".tray button:has-text('Hide')").click();
  await snap("04-pdf-source");
  await page.locator(".tray button:has-text('Show')").click();

  // ---- what cannot be read, and what is already here ----
  await page.goto(`${base}/#/sources`); await page.waitForSelector(".recent-uploads");
  await page.locator(".tray button:has-text('Clear')").click();
  check("finished rows can be cleared", await page.locator(".tray").count() === 0);
  await drop(["scanned-contract.pdf", "northwind-account-review.pdf", { name: "holiday.png", b64: "iVBORw0KGgo=" }, "q4-renewals.pptx"]);
  await allDone(); await settle(600);
  const rows = Object.fromEntries(await page.locator(".tray .up").evaluateAll(els => els.map(e => [e.querySelector(".name").innerText, { state: e.dataset.state, msg: e.querySelector(".msg").innerText }])));
  check("a scanned PDF is refused with the reason", rows["scanned-contract.pdf"].state === "bad" && rows["scanned-contract.pdf"].msg.includes("no text in it"), JSON.stringify(rows["scanned-contract.pdf"]));
  check("a kind of file that is not read never leaves the browser", rows["holiday.png"].state === "bad" && rows["holiday.png"].msg.includes(".png files are not read"));
  check("a file that is already here is recognised, not read twice", rows["northwind-account-review.pdf"].state === "ok" && rows["northwind-account-review.pdf"].msg.includes("Already here"));
  check("slides are read", rows["q4-renewals.pptx"].state === "ok" && /\d+ facts?/.test(rows["q4-renewals.pptx"].msg), JSON.stringify(rows["q4-renewals.pptx"]));
  await page.waitForFunction(() => /already here/.test(document.querySelector(".toasts").innerText), null, { timeout: 8000 }).catch(() => {});
  const said = await page.locator(".toasts").innerText();
  check("the summary does not count the file that was already here as new", /1 file read: \d+ facts? added\. 1 already here\. 2 could not be read/.test(said), said);
  check("the header says how many were added and how many were not", (await text(".tray header")).includes("2 files added, 2 not"));
  const n2 = (await get("/ui/summary")).counts.documents;
  check("only the new file became a source", n2 === before.counts.documents + 4, `${n2}`);
  await snap("05-refused-and-duplicate");

  // ---- the button, for people who do not drag ----
  await page.locator(".tray button:has-text('Clear')").click();
  await page.locator("[data-testid=file-input]").setInputFiles(path.join(dir, "q4-renewals.md"));
  await allDone();
  check("choosing a file with the button does the same as dropping it", (await text(".tray")).includes("q4-renewals.md") && /fact/.test(await text(".tray")));

  // ---- a reload in the middle keeps the tray honest ----
  await page.route("**/ui/uploads?ids=*", async route => { const res = await route.fetch().catch(() => null); if (!res) return; const body = await res.json();
    body.items = body.items.map(u => ({ ...u, status: "running", stage: "facts", finished_at: null })); await route.fulfill({ response: res, json: body }).catch(() => {}); });
  await page.reload(); await page.waitForSelector(".tray .up[data-state=run]");
  check("after a reload the tray still shows what was being added", (await text(".tray")).includes("Extracting facts"));
  await page.unroute("**/ui/uploads?ids=*"); await allDone();

  // ---- looking at the past: nothing can be added there ----
  await page.evaluate(() => { sessionStorage.setItem("ontosvc.time", JSON.stringify({ valid_at: "2026-06-01" })); });
  await page.reload(); await page.waitForSelector(".dropzone");
  const nBefore = await page.locator(".tray .up").count();
  await drop(["halcyon-freight-call.txt"]); await settle(500);
  check("files cannot be added while looking at another point in time", await page.locator(".tray .up").count() === nBefore && (await text(".toasts")).includes("another point in time"));
  await page.evaluate(() => sessionStorage.removeItem("ontosvc.time")); await page.reload(); await page.waitForSelector(".dropzone");

  // ---- removing a source that was added by mistake ----
  const docs = await get("/ui/documents?q=Copperfield%20Health%20onboarding");
  await page.goto(`${base}/#/sources/${docs.items[0].id}`); await page.waitForSelector(".reader");
  const facts = Object.keys((await get(`/ui/documents/${docs.items[0].id}`)).facts);
  await page.locator("button:has-text('Remove this source')").click();
  await page.waitForSelector(".modal");
  check("removing asks first and says what happens to the facts", (await text(".modal")).includes("Facts that rest only on it are retracted"));
  await snap("06-remove");
  await page.locator(".modal button:has-text('Remove the source')").click();
  await page.waitForFunction(() => location.hash.startsWith("#/sources") && !location.hash.includes("doc_"));
  await settle(800);
  const gone = await get("/ui/documents?q=Copperfield%20Health%20onboarding");
  const left = await Promise.all(facts.slice(0, 5).map(f => get(`/ui/facts/${f}`)));
  check("the source is gone and facts that had no other source are retracted", gone.total === 0 && facts.length > 0 && left.some(f => f.state === "retracted" || f.status === "retracted" || f.detail), JSON.stringify(left[0]).slice(0, 200));

  // ---- narrow screen ----
  await page.setViewportSize({ width: 420, height: 800 });
  await page.goto(`${base}/#/sources`); await page.waitForSelector(".dropzone");
  await drop(["halcyon-freight-call.txt"]); await allDone();
  const box = await page.locator(".tray").boundingBox();
  check("on a narrow screen the tray stays inside the window", box.x >= 0 && box.x + box.width <= 420, JSON.stringify(box));

  check("no browser errors", errors.length === 0, errors.slice(0, 5).join(" | "));
  await browser.close();
  console.log(failed ? `${failed} check(s) failed` : "all checks passed");
  process.exit(failed ? 1 : 0);
})();
