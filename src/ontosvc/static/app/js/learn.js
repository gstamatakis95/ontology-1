// Learning: what the service has taken from people's verdicts, and whether its confidence is getting better at
// predicting the next one. Also the pieces the review queue borrows: the score with its three parts and the
// strip that says what the last verdict changed.
import { html, useState, useRef, api, act, reviewer, useData, Loading, href, plural, when } from "./ui.js";

const pct = v => Math.round(v * 100) + "%";
const two = v => (v == null ? "n/a" : v.toFixed(2));
const factText = f => f ? `${f.subject || "?"} ${f.property} ${f.object ?? ""}`.trim() : "";

// ---- borrowed by the review queue ---------------------------------------------------------------------
export function ActiveScore({ it }) {
  const p = it.parts, w = { fix: 0.7, learn: 0.2, risk: 0.1 };
  return html`<div class="score" title=${`Score ${it.score} of 100\nChance it is wrong ${pct(p.wrong)}, weighed by what depends on it: ${two(p.fix)} (weight ${w.fix})\nWhat your answer teaches about other facts: ${two(p.learn)} (weight ${w.learn})\nKnown trouble: ${two(p.risk)} (weight ${w.risk})`}>
    <b class="num">${it.score}</b><i><u style="width:${100 * w.fix * p.fix}%" class="s-u"></u><u style="width:${100 * w.learn * p.learn}%" class="s-l"></u><u style="width:${100 * w.risk * p.risk}%" class="s-r"></u></i></div>`;
}

export function LearnChip({ it }) {
  const l = it.learn;
  if (!l) return null;
  const moved = Math.abs(l.p - l.p0) >= 0.05;
  return html`<span class="lchip" title=${moved ? `Out of the box the agents said ${two(l.p0)}. Reviews of similar facts moved it to ${two(l.p)}.` : "The chance that a reviewer rejects or corrects this fact, as the service sees it now."}>
    <b class="num">${pct(1 - l.p)}</b> likely wrong${moved ? html`<span class="was num">${l.p < l.p0 ? "▲" : "▼"} was ${pct(1 - l.p0)}</span>` : null}</span>`;
}

export function LearnStrip({ learned, order, onOrder }) {
  const last = learned && learned.last;
  return html`<div class="lstrip">
    <svg width="18" height="18" viewBox="0 0 18 18" aria-hidden="true"><path d="M2 13l4-5 3 3 6-8" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/><circle cx="15" cy="3" r="2" fill="currentColor"/></svg>
    <span class="grow">${order === "classic" ? html`<b>Fixed order.</b> The queue ignores what reviewers have decided so far.`
      : !learned || !learned.labels ? html`<b>This queue learns as you go.</b> Accept or reject a few facts and it re-scores the rest from your answers.`
      : html`<b>Learning from ${plural(learned.labels, "verdict")}.</b> ${last && last.moved ? html`The last ${last.verdicts === 1 ? "one" : last.verdicts} re-scored ${plural(last.moved, "unchecked fact")}${last.down || last.up ? html` <span class="dim">(${last.down} less sure, ${last.up} more sure)</span>` : null}.` : "The last one changed no other score."}`}
      ${" "}<a class="link" href=${href("learning")}>See what it has learned</a></span>
    <div class="seg" role="group" aria-label="Queue order"><button aria-pressed=${order !== "classic"} onClick=${() => onOrder("")} title="Re-scored from every verdict">Learning</button>
      <button aria-pressed=${order === "classic"} onClick=${() => onOrder("classic")} title="The fixed formula: one minus confidence, impact, known trouble">Fixed</button></div></div>`;
}

// ---- charts ----------------------------------------------------------------------------------------------
function Trend({ trend, window: win }) {
  const [hover, setHover] = useState(null), box = useRef();
  const W = 640, H = 220, L = 38, R = 118, T = 14, B = 30;
  if (trend.length < 2) return html`<p class="help">The line starts with the second verdict.</p>`;
  const max = Math.max(0.1, ...trend.map(t => Math.max(t.box, t.learned))), top = Math.ceil(max * 10) / 10;
  const x = n => L + (W - L - R) * (n - 1) / Math.max(1, trend.length - 1), y = v => T + (H - T - B) * (1 - v / top);
  const path = k => trend.map((t, i) => `${i ? "L" : "M"}${x(t.n).toFixed(1)},${y(t[k]).toFixed(1)}`).join("");
  const end = trend[trend.length - 1];
  let ly = y(end.learned), by = y(end.box);
  if (Math.abs(ly - by) < 26) { const mid = (ly + by) / 2, up = end.box >= end.learned ? -1 : 1; by = mid + up * 13; ly = mid - up * 13; }
  const ticks = [0, top / 2, top], xt = [...new Set([1, Math.round(trend.length / 2), trend.length])];
  const move = e => { const r = box.current.getBoundingClientRect(), px = (e.clientX - r.left) * W / r.width;
    const i = Math.max(0, Math.min(trend.length - 1, Math.round((px - L) / (W - L - R) * (trend.length - 1)))); setHover(i); };
  const h = hover == null ? null : trend[hover];
  return html`<div class="chart" ref=${box} onMouseMove=${move} onMouseLeave=${() => setHover(null)}>
    <svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Error of the stated confidence over the last ${win} verdicts. Learned confidence ends at ${two(end.learned)}, out-of-the-box confidence at ${two(end.box)}.">
      ${ticks.map(t => html`<g><line x1=${L} x2=${W - R} y1=${y(t)} y2=${y(t)} class="grid"/><text x=${L - 6} y=${y(t) + 4} text-anchor="end" class="tick">${t.toFixed(2)}</text></g>`)}
      ${xt.map(n => html`<text x=${x(n)} y=${H - 10} text-anchor="middle" class="tick">${n}</text>`)}
      <path d=${path("box")} class="ref"/><path d=${path("learned")} class="main"/>
      <circle cx=${x(end.n)} cy=${y(end.learned)} r="4.5" class="dot main"/><circle cx=${x(end.n)} cy=${y(end.box)} r="4" class="dot ref"/>
      <text x=${x(end.n) + 10} y=${ly + 4} class="lab"><tspan class="strong">${two(end.learned)}</tspan> after learning</text>
      <text x=${x(end.n) + 10} y=${by + 4} class="lab"><tspan class="strong">${two(end.box)}</tspan> out of the box</text>
      ${h && html`<g><line x1=${x(h.n)} x2=${x(h.n)} y1=${T} y2=${H - B} class="cross"/><circle cx=${x(h.n)} cy=${y(h.box)} r="4" class="dot ref"/><circle cx=${x(h.n)} cy=${y(h.learned)} r="4.5" class="dot main"/></g>`}
    </svg>
    ${h && html`<div class="tip" style="left:${Math.min(72, 100 * x(h.n) / W)}%"><b>After ${plural(h.n, "verdict")}</b>
      <span><i class="k main"></i>After learning <b class="num">${two(h.learned)}</b></span><span><i class="k ref"></i>Out of the box <b class="num">${two(h.box)}</b></span>
      <span class="dim">${pct(h.hit)} of the last ${Math.min(win, h.n)} needed fixing</span></div>`}
    <div class="xlab">Verdicts given</div>
    <details class="tview"><summary>Show as a table</summary><table class="list"><thead><tr><th class="r">Verdicts</th><th class="r">After learning</th><th class="r">Out of the box</th><th class="r">Needed fixing</th></tr></thead><tbody>
      ${trend.filter((t, i) => i % 5 === 4 || i === trend.length - 1).map(t => html`<tr><td class="r num">${t.n}</td><td class="r num">${two(t.learned)}</td><td class="r num">${two(t.box)}</td><td class="r num">${pct(t.hit)}</td></tr>`)}</tbody></table></details>
  </div>`;
}

function Reliability({ bins, title, tone }) {
  const rows = bins.filter(b => b.n);
  return html`<div class="rel"><h3>${title}</h3>
    ${rows.length ? rows.map(b => { const gap = Math.abs(b.said - b.kept);
      return html`<div class="relrow" title="Said ${pct(b.said)} on average. People kept ${pct(b.kept)} of ${b.n}.">
        <span class="num dim">${b.lo.toFixed(1)} to ${b.hi.toFixed(1)}</span>
        <div class="track"><i class="span" style="left:${100 * Math.min(b.said, b.kept)}%;width:${100 * gap}%"></i><i class="said" style="left:${100 * b.said}%"></i><i class="kept ${tone}" style="left:${100 * b.kept}%"></i></div>
        <span class="num">${pct(b.kept)}<span class="faint"> of ${b.n}</span></span></div>`; })
      : html`<p class="help">Nothing in any band yet.</p>`}</div>`;
}

function Pattern({ p }) {
  const bad = p.after != null && p.before != null && p.after < p.before, n = p.kept + p.wrong;
  const reject = () => confirm(`Reject the ${plural(p.unchecked, "unchecked fact")} of “${p.property}”${p.wording ? ` worded “${p.wording}”` : ""}? They leave the live data and the agents will not extract them again.`) &&
    act(() => api("/review/tags/bulk", { method: "POST", body: { items: p.ids.map(id => ({ kind: "fact", id, review: "REJECTED", reviewer: reviewer() })) } }), `Rejected ${plural(p.ids.length, "fact")}`);
  return html`<tr><td><a class="name" href=${href("ontology", p.property_id)}>${p.property}</a>${p.domain && html` <span class="tag class">${p.domain}</span>`}
      ${p.wording && html`<div class="dim small">worded “${p.wording}…”</div>`}</td>
    <td><div class="kw" role="img" aria-label="${p.kept} kept, ${p.wrong} rejected or corrected">${p.kept ? html`<i class="ACCEPTED" style="flex:${p.kept}"></i>` : null}${p.wrong ? html`<i class="REJECTED" style="flex:${p.wrong}"></i>` : null}</div>
      <span class="small num">${p.kept} of ${n} kept</span></td>
    <td>${p.unchecked && p.before != null ? html`<span class="shift ${bad ? "down" : "up"}"><span class="num dim">${two(p.before)}</span><svg width="26" height="10" viewBox="0 0 26 10" aria-hidden="true"><path d="M1 5h21M18 1l5 4-5 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg><b class="num">${two(p.after)}</b></span>
        <div class="small dim">on ${plural(p.unchecked, "unchecked fact")}</div>` : html`<span class="faint small">none left unchecked</span>`}</td>
    <td class="decide">${p.unchecked > 0 && html`<a class="btn sm" href=${href("facts", null, { property_id: p.property_id, review: "UNREVIEWED", sort: "confidence" })}>Look at them</a>`}
      ${p.unchecked > 0 && p.wrong >= 3 && p.kept === 0 && p.after < 0.35 ? html` <button class="btn sm danger" onClick=${reject}>Reject the remaining ${p.unchecked}</button>` : null}</td></tr>`;
}

export function LearningView() {
  const state = useData(() => api("/ui/learn"), []);
  return html`<div class="learn">
    <div class="page-head"><div><h1>Learning</h1><p class="lede">Every accept, reject and edit teaches the service how far to trust its own extractions. Nothing waits for it: facts are live at once, and each verdict re-scores the ones nobody has checked yet and reorders the review queue.</p></div>
      <span class="grow"></span><a class="btn primary" href=${href("review")}>Review the next facts</a></div>
    <${Loading} state=${state}>${d => { const s = d.skill.all, last = d.last;
      if (!d.labels) return html`<div class="panel empty"><b>No verdicts yet</b>Accept or reject a few facts in the <a class="link" href=${href("review")}>review queue</a>. From the first answer on, this page shows what the service took from it: which wordings it stopped trusting, how its confidence compares with what people decide, and how many wrong facts it thinks are still unchecked.</div>`;
      return html`<div class="stack" style="gap:18px">
        ${last && html`<section class="panel lastv"><div class="body">
          <div class="row" style="gap:6px"><span class="tag flag">Latest</span><b>${last.because ? html`${last.because.review === "REJECTED" ? "Rejected" : "Accepted"}: ${factText(last.because)}` : "A verdict came in"}</b><span class="faint small">${when(last.at)}</span></div>
          <p style="margin-top:4px">${last.moved ? html`The service re-scored <b>${plural(last.moved, "unchecked fact")}</b>: ${last.down} it now trusts less, ${last.up} more.` : "No other fact changed its score: this answer was what the service expected."}</p>
          ${last.top.length > 0 && html`<div class="moves">${last.top.slice(0, 5).map(m => html`<a href=${href("item", "fact/" + m.id)} class=${m.to < m.from ? "down" : "up"}><span class="grow">${factText(m.fact)}</span>
            <span class="num dim">${two(m.from)}</span><svg width="22" height="10" viewBox="0 0 26 10" aria-hidden="true"><path d="M1 5h21M18 1l5 4-5 4" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg><b class="num">${two(m.to)}</b></a>`)}</div>`}
        </div></section>`}
        <div class="tiles">
          <div class="tile"><b class="num">${d.labels}</b><span>verdicts taken in</span><small>${d.kept} kept, ${d.wrong - d.edited} rejected, ${d.edited} corrected</small></div>
          <div class="tile"><b class="num">${s.foreseen} of ${s.n}</b><span>verdicts the service saw coming</span><small>Out of the box it would have been ${s.foreseen_box} of ${s.n}</small></div>
          <a class="tile" href=${href("facts", null, { review: "UNREVIEWED", sort: "confidence" })}><b class="num">about ${Math.round(d.wrong_left)}</b><span>wrong facts still unchecked, estimated</span><small>Among ${d.unchecked.toLocaleString()} unchecked. The untrained estimate says ${Math.round(d.wrong_left_box)}</small></a>
          <div class="tile"><b class="num">${d.spot.n ? `${d.spot.kept} of ${d.spot.n}` : "none yet"}</b><span>random spot checks kept</span><small>A fair sample of everything, so the confidence does not drift low</small></div>
        </div>
        <div class="grid2">
          <section class="panel"><header><h2>Is the confidence getting better at predicting people?</h2></header><div class="body">
            <p class="help" style="margin-bottom:8px">How far the stated confidence was from each verdict, averaged over the last ${d.window} (Brier score: 0 is perfect, 0.25 is a coin toss). Each fact is scored with what the service believed <em>before</em> its verdict, so the line cannot flatter itself. The dashed line is the same facts with the untrained, out-of-the-box confidence.</p>
            <${Trend} trend=${d.trend} window=${d.window}/>
            <p class="help" style="margin-top:8px">These are the facts people chose to look at, mostly because the queue suspected them, so they are harder than the average fact.</p></div></section>
          <section class="panel"><header><h2>When it says 0.9, do people keep 90%?</h2></header><div class="body">
            <p class="help" style="margin-bottom:10px">Reviewed facts grouped by the confidence they carried before review. The tick is what the service said, the dot is the share people kept. The shorter the bar between them, the more honest the number.</p>
            <div class="rels"><${Reliability} bins=${d.reliability.learned} title="After learning" tone="main"/><${Reliability} bins=${d.reliability.box} title="Out of the box" tone="ref"/></div>
            <div class="legend" style="margin-top:10px"><span><i class="k said"></i>confidence stated</span><span><i class="k main dot"></i>share people kept</span></div></div></section>
        </div>
        <section class="panel"><header><h2 class="grow">What the reviews taught it</h2><span class="dim small">Largest effect on unchecked facts first</span></header>
          ${d.patterns.length ? html`<table class="list"><thead><tr><th>Facts of this kind</th><th style="width:22%">What people decided</th><th style="width:22%">Confidence of the rest</th><th></th></tr></thead><tbody>
            ${d.patterns.map(p => html`<${Pattern} key=${p.key} p=${p}/>`)}</tbody></table>`
            : html`<div class="empty"><b>No pattern yet</b>So far every verdict agreed with what the service expected. A pattern shows up here when people keep rejecting, or keep accepting, one kind of fact.</div>`}</section>
        <div class="grid2">
          <section class="panel"><header><h2>Passed on to the agents</h2></header><div class="body">
            <p class="help" style="margin-bottom:8px">Besides the confidence, each correction leaves a rule the agents follow the next time they read a source.</p>
            <div class="taught"><div><b class="num">${d.taught.blocked_facts}</b><span>rejected facts they will not extract again</span></div>
              <div><b class="num">${d.taught.examples}</b><span>corrections shown to the extractor as examples, spread over the properties people corrected</span></div>
              <div><b class="num">${d.taught.wordings}</b><span>wordings with a corrected reading (stated, denied, hypothetical)</span></div>
              <div><b class="num">${d.taught.names}</b><span>names to keep apart, join or ignore</span></div></div>
            <p style="margin-top:8px"><a class="link small" href=${href("guidance")}>See and prune these rules</a></p></div></section>
          <section class="panel"><header><h2>How the queue picks the next fact</h2></header><div class="body how">
            <div><i class="sw s-u"></i><div><b>Fix</b> ${pct(d.weights.fix)} of the score. The chance the fact is wrong, as learned so far, times how much depends on it.</div></div>
            <div><i class="sw s-l"></i><div><b>Learn</b> ${pct(d.weights.learn)}. How much one answer here would tell the service about other unchecked facts of the same property, wording or class.</div></div>
            <div><i class="sw s-r"></i><div><b>Known trouble</b> ${pct(d.weights.risk)}. A conflict with another fact, a broken ontology rule, a single source.</div></div>
            <div><i class="sw s-s"></i><div><b>Spot checks.</b> Every ${d.weights.spot_every}th place goes to a fact drawn at random. Without them the service would only ever see its suspects and would end up doubting everything.</div></div>
          </div></section>
        </div>
      </div>`; }}<//>
  </div>`;
}
