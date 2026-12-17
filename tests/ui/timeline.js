// Browser test for the timeline screen: both sliders, the graph at a point, what changed, the story of one entity.
//
//   ontosvc demo --db sqlite:///t.db --domain temporal --port 8765 &
//   node tests/ui/timeline.js http://127.0.0.1:8765 [screenshot-dir]
//
// Needs Node 18+ and Playwright. It is not part of the pytest run. It only reads, so the database can be reused.
const { chromium } = require("playwright");
const fs = require("fs");

const base = process.argv[2] || "http://127.0.0.1:8765";
const shots = process.argv[3];
const get = async p => (await fetch(base + p)).json();
let failed = 0;
const check = (name, ok, detail = "") => { console.log(`${ok ? "ok  " : "FAIL"} ${name}${ok ? "" : " " + detail}`); if (!ok) failed++; };

(async () => {
  const browser = await chromium.launch();
  const ctx = await browser.newContext({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: shots ? 2 : 1 });
  const page = await ctx.newPage();
  const errors = [], bad = [];
  page.on("pageerror", e => errors.push(e.message));
  page.on("console", m => m.type() === "error" && errors.push(m.text()));
  page.on("response", r => r.status() >= 500 && bad.push(`${r.status()} ${r.url()}`));
  const snap = async (name, sel) => { if (!shots) return; fs.mkdirSync(shots, { recursive: true }); await page.waitForTimeout(900);
    await (sel ? await page.$(sel) : page).screenshot({ path: `${shots}/${name}.png` }); };
  const drawn = () => page.evaluate(() => document.querySelector(".tl-stage canvas").__stage.drawn());
  const stepText = () => page.textContent(".tl-axis.tx .tl-value b");
  const press = async (key, n = 1) => { for (let i = 0; i < n; i++) await page.keyboard.press(key); await page.waitForTimeout(350); };

  const film = await get("/temporal/film");
  const n = film.steps.length;
  check("the film has entities, facts with versions, and steps", film.nodes.length > 5 && film.facts.length > 10 && n > 5 && film.facts.every(f => f.versions.length), `${film.nodes.length}/${film.facts.length}/${n}`);
  check("steps are in order and each changed something", film.steps.every((s, i) => (!i || film.steps[i - 1].at <= s.at) && Object.keys(s.tally).length));
  check("a person's correction is a step of its own", film.steps.some(s => s.kind === "person" && s.by));

  await page.goto(`${base}/#/timeline`); await page.waitForSelector(".tl-stage canvas"); await page.waitForTimeout(900);
  check("the page opens on today with everything known", /Everything known now/.test(await stepText()) && /today/.test(await page.textContent(".tl-axis.valid .tl-value")));
  check("one mark per step on the knowledge slider", (await page.$$eval(".tl-track.tx .mark", e => e.length)) === n);

  // the frames worked out in the browser are the answers the service gives for the same point
  const days = [film.valid.min, "2026-03-15", "2026-05-01", "2026-07-20", film.now.slice(0, 10)];
  let same = 0, total = 0, worst = "";
  for (const day of days) for (const k of [Math.ceil(n / 5), Math.ceil(n / 2), n - 3, n]) {
    const t = k >= n ? null : film.steps[k - 1].at;
    const mine = await page.evaluate(([f, day, t]) => { const T = window.__timeline, m = T.prepare(f); return T.edgesAt(m, T.dms(day), t); }, [film, day, t]);
    const srv = await get(`/ui/instances/graph?limit=800&valid_at=${day}${t ? "&tx_at=" + encodeURIComponent(t) : ""}`);
    const theirs = srv.edges.filter(e => e.stance === "asserted").map(e => e.id).sort();
    total++; if (JSON.stringify(mine) === JSON.stringify(theirs)) same++; else worst = `${day} step ${k}: page ${mine.length} links, service ${theirs.length}`;
  }
  check(`the graph at a point matches the service's time-travel read (${total} points)`, same === total, worst);

  const now = await drawn();
  check("the canvas draws the links that hold today", now.edges.length > 5 && now.edges.length === (await get("/ui/instances/graph?limit=800")).edges.filter(e => e.stance === "asserted").length, String(now.edges.length));
  await snap("timeline-now");

  // step back through what we knew
  await press("ArrowLeft");
  check("left arrow goes one step back in knowledge", new RegExp(`Step ${n - 1} of ${n}`).test(await stepText()), await stepText());
  const iPerson = film.steps.findIndex(s => s.kind === "person" && s.tally.redated);
  if (iPerson >= 0) {
    await press("ArrowLeft", n - 1 - (iPerson + 1));
    const side = await page.textContent(".tl-side");
    check("a person's step names the person and lists the corrected dates", side.includes(film.steps[iPerson].by) && /Dates corrected/i.test(side), side.slice(0, 160));
    await page.click(".tl-change.redated .plain"); await page.waitForSelector(".tl-story .bar"); await page.waitForTimeout(400);
    check("the story draws the earlier belief as an outline", (await page.$$eval(".tl-story rect.ghost", e => e.length)) >= 1);
    await snap("timeline-person-correction");
    await page.evaluate(() => window.scrollTo(0, 0));
  }
  await page.focus(".tl-track.tx .handle"); await page.keyboard.press("Home"); await page.waitForTimeout(400);
  const none = await drawn();
  check("before the first source nothing is drawn", none.edges.length === 0 && none.nodes.length === 0 && /Before the first source/.test(await stepText()));
  await page.click(".tl-axis.tx .tl-transport button >> nth=1"); await page.waitForTimeout(2700);
  const played = await stepText();
  check("play walks forward through the steps", /Step [2-9] of/.test(played), played);
  await page.click(".tl-axis.tx .tl-transport button >> nth=1");
  const mid = Math.ceil(n * 0.55);
  await page.focus(".tl-track.tx .handle"); await page.keyboard.press("Home"); await press("ArrowRight", mid);
  const d1 = await drawn(), t1 = film.steps[mid - 1].at;
  const want = await page.evaluate(([f, v, t]) => { const T = window.__timeline, m = T.prepare(f); return T.edgesAt(m, m.today, t); }, [film, null, t1]);
  check("the canvas shows the frame of the chosen step", JSON.stringify(d1.edges) === JSON.stringify(want), `${d1.edges.length} vs ${want.length}`);
  await snap("timeline-earlier-knowledge");

  // the world axis
  await page.click(".tl-axis.tx .tl-value .btn");
  await page.click(".tl-axis.valid .tl-transport button >> nth=0"); await page.waitForTimeout(400);
  check("the previous-change button moves the day and the list says what began or ended", /The world on/.test(await page.textContent(".tl-why")) && (await page.$$eval(".tl-change", e => e.length)) >= 1);
  for (let i = 0; i < 9; i++) await page.click(".tl-axis.valid .tl-transport button >> nth=0");
  await page.waitForTimeout(500);
  const dw = await drawn();
  check("an earlier day draws a different graph, with its changes marked", JSON.stringify(dw.edges) !== JSON.stringify(now.edges) && (dw.marked.length >= 1 || (await page.$$eval(".tl-change", e => e.length)) >= 1));
  await page.keyboard.press("Escape"); await snap("timeline-world");

  // pin and compare across both axes
  await page.click("text=Pin this point to compare"); await page.keyboard.press("Shift+ArrowLeft"); await page.keyboard.press("Shift+ArrowLeft"); await press("ArrowLeft", 12);
  check("a pinned point is compared across both axes", /Since the pinned point/.test(await page.textContent(".tl-why")) && (await page.$$eval(".tl-change", e => e.length)) >= 2);
  await snap("timeline-pinned");
  await page.click("text=Unpin");

  // a node opens its story; a bar opens the history of the fact
  await page.click(".tl-axis.tx .tl-value .btn"); await page.waitForTimeout(400);
  const busy = film.nodes.filter(x => x.class_id === "Account").sort((a, b) => film.facts.filter(f => f.s === b.id).length - film.facts.filter(f => f.s === a.id).length)[0];
  const pos = await page.evaluate(id => document.querySelector(".tl-stage canvas").__stage.at(id), busy.id);
  await page.mouse.click(pos[0], pos[1]); await page.waitForSelector(".tl-story .bar"); await page.waitForTimeout(300);
  check("clicking an entity shows its story", (await page.textContent(".tl-story h2")) === busy.name && (await page.$$eval(".tl-story .bar", e => e.length)) >= 3);
  const before = await page.textContent(".tl-axis.valid .tl-value b");
  await page.$eval(".tl-lanes svg", el => el.scrollIntoView({ block: "center" })); await page.waitForTimeout(200);
  const box = await (await page.$(".tl-lanes svg")).boundingBox();
  await page.mouse.click(box.x + box.width * 0.45, box.y + 6); await page.waitForTimeout(300);
  check("clicking the story moves the day", (await page.textContent(".tl-axis.valid .tl-value b")) !== before);
  await page.click(".tl-story .bar >> nth=0"); await page.waitForSelector(".fhist ol li");
  check("a bar opens every belief we held about the fact", (await page.$$eval(".fhist ol li", e => e.length)) >= 1);
  await page.keyboard.press("Escape");

  // one entity
  await page.click("text=Focus the timeline on it"); await page.waitForSelector(".page-head .chip"); await page.waitForTimeout(900);
  const own = await get(`/temporal/film?focus=${busy.id}`);
  check("focusing follows one entity: its own steps and its story on top", (await page.$$eval(".tl-track.tx .mark", e => e.length)) === own.steps.length && own.steps.length < n && (await page.textContent(".tl-story h2")) === busy.name);
  await page.focus(".tl-track.tx .handle"); await press("ArrowLeft", Math.max(1, Math.floor(own.steps.length / 3)));
  await snap("timeline-entity");
  const url = page.url();
  check("the address keeps the point", /known=/.test(url), url);
  const stepBefore = await stepText();
  await page.reload(); await page.waitForSelector(".tl-stage canvas"); await page.waitForTimeout(900);
  check("a reload opens the same moment", (await stepText()) === stepBefore, `${await stepText()} vs ${stepBefore}`);

  // hand the point to the rest of the workbench
  await page.click("text=Open the workbench at this point"); await page.waitForSelector(".timebanner");
  check("the workbench can be opened at the point", /as we knew it/.test(await page.textContent(".timebanner")));
  await page.click(".timebanner .btn"); await page.waitForTimeout(400);
  await page.goto(`${base}/#/entities/${busy.id}`); await page.waitForSelector(".timeline"); await page.click("text=Play it back on both time axes"); await page.waitForSelector(".tl-story .bar");
  check("the entity page links to its timeline", page.url().includes(`#/timeline/${busy.id}`));

  // two sources that disagree about one day: both statements are marked, here and in the story
  const held = film.facts.find(f => f.one && f.versions[f.versions.length - 1].state === "pending");
  check("the demo holds a statement back because another source disagrees", !!held);
  if (held) {
    await page.goto(`${base}/#/timeline/${held.s}?on=${held.versions[held.versions.length - 1].vf.slice(0, 10)}`); await page.waitForSelector(".tl-story .bar"); await page.waitForTimeout(900);
    await page.waitForTimeout(shots ? 4000 : 0);
    const side = await page.textContent(".tl-side");
    check("statements that cannot both be true are listed and marked", /Cannot both be true/i.test(side) && (await page.$$eval(".tl-change.conflict", e => e.length)) === 2 && (await page.$$eval(".tl-story .bar.clash", e => e.length)) === 2, side.slice(0, 200));
    await snap("timeline-conflict");
  }

  // dark, for the document
  if (shots) { const dark = await browser.newContext({ viewport: { width: 1440, height: 1000 }, deviceScaleFactor: 2, colorScheme: "dark" }); const p2 = await dark.newPage();
    const k = film.steps[Math.ceil(n * 0.7)].at; await p2.goto(`${base}/#/timeline?on=2026-04-06&known=${encodeURIComponent(k)}`); await p2.waitForSelector(".tl-stage canvas"); await p2.waitForTimeout(1500);
    await p2.screenshot({ path: `${shots}/timeline-dark.png` }); await dark.close(); }

  // a large slice: 400 entities, 6,000 facts, 18,000 versions, 240 steps. Scrubbing must stay smooth.
  const big = (() => { let s = 7; const r = () => (s = (s * 16807) % 2147483647) / 2147483647, iso = i => new Date(Date.UTC(2026, 0, 1) + i * 60000).toISOString().replace("Z", "000+00:00"), day = i => new Date(Date.UTC(2025, 0, 1) + i * 86400000).toISOString().slice(0, 10);
    const nodes = Array.from({ length: 400 }, (_, i) => ({ id: "n" + i, name: "Entity " + i, class_id: "C" + (i % 5), class: "class " + (i % 5), degree: 3 + (i % 9), known_from: iso(i), focus: false }));
    const facts = Array.from({ length: 6000 }, (_, i) => { const a = Math.floor(r() * 400), b = (a + 1 + Math.floor(r() * 12)) % 400, t0 = 400 + Math.floor(r() * 20000), d0 = Math.floor(r() * 600);
      return { id: "f" + i, s: "n" + a, o: "n" + b, p: "p" + (i % 4), label: "rel " + (i % 4), one: false, value: null, stance: "asserted",
        versions: [[null, t0, t0 + 300], [d0 + 200, t0 + 300, t0 + 900], [d0 + 150, t0 + 900, null]].map(([end, f, t]) => ({ vf: day(d0), vt: end ? day(end) : null, tf: iso(f), tt: t ? iso(t) : null, state: end ? "superseded" : "committed", who: "agent", by: "population", why: "run x", locked: false, conf: 0.8, phrase: null })) }; });
    const steps = Array.from({ length: 240 }, (_, i) => ({ at: iso(400 + (i + 1) * 91), from: iso(400 + i * 91), kind: "source", by: null, label: "Read source " + i, sources: [], n_sources: 1, tally: { learned: 3 }, why: [], folded: 1 }));
    return { focus: null, nodes, facts, steps, pairs: [], valid: { min: day(0), max: day(800) }, now: new Date().toISOString(), total: { entities: 400, versions: 18000 }, truncated: false, log_cut: false }; })();
  await page.route("**/temporal/film**", r => r.fulfill({ json: big }));
  await page.goto(`${base}/#/timeline?big=1`); await page.waitForSelector(".tl-stage canvas"); await page.waitForTimeout(2500);
  const ms = await page.evaluate(async () => { const h = document.querySelector(".tl-track.tx .handle"); h.focus(); const t0 = performance.now();
    for (let i = 0; i < 20; i++) { h.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowLeft", bubbles: true })); await new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r))); }
    return (performance.now() - t0) / 20; });
  check(`a slice of 400 entities and 18,000 versions scrubs smoothly (${ms.toFixed(0)} ms a step)`, ms < 120, `${ms.toFixed(0)} ms`);
  await page.unroute("**/temporal/film**");

  check("no script errors and no failed requests", !errors.length && !bad.length, [...errors, ...bad].slice(0, 3).join(" | "));
  await browser.close();
  console.log(failed ? `\n${failed} check(s) failed` : "\nall checks passed");
  process.exit(failed ? 1 : 0);
})();
