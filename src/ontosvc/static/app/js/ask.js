// Ask the graph: a question in plain words, an answer whose every sentence points at numbered facts, and beside
// it those facts with the words of their sources. The answer also says how the question was read (which
// entities, which property, which day in the world, which moment of our knowledge) and lets a person change it.
import { html, useState, useEffect, useRef, useCallback, api, useData, useOutside, bus, href, timeView, Status, Conf, Quote, toast } from "./ui.js";
import { FactHistory } from "./temporal.js";

if (!document.querySelector("link[data-ask]")) {   // this screen's own stylesheet, so it stays out of app.css
  const l = Object.assign(document.createElement("link"), { rel: "stylesheet", href: "/app/ask.css" });
  l.dataset.ask = "1"; document.head.appendChild(l);
}

const DAY = 86400000;
const ms = v => (v ? new Date(v.length === 10 ? v + "T00:00:00Z" : v).getTime() : null);
const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const day = v => { if (!v) return ""; const d = new Date(ms(v)); return `${d.getUTCDate()} ${MON[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };   // the same form the answer text uses
const span = c => (c.valid_from && c.valid_to ? `${day(c.valid_from)} to ${day(c.valid_to)}` : c.valid_from ? `since ${day(c.valid_from)}` : c.valid_to ? `until ${day(c.valid_to)}` : "no dates known");
const KEY = "ontosvc.ask";
const load = () => { try { return JSON.parse(sessionStorage.getItem(KEY) || "[]"); } catch { return []; } };
const save = turns => { try { sessionStorage.setItem(KEY, JSON.stringify(turns.filter(t => t.a).slice(-20))); } catch { /* full or blocked: the conversation just does not survive a reload */ } };
const writerPref = { get: () => localStorage.getItem("ontosvc.ask.writer") || "rules", set: v => localStorage.setItem("ontosvc.ask.writer", v) };

// ---- answer text: **bold**, [n] citations, "- " lists ------------------------------------------------------
function Inline({ text, turn, hot, setHot }) {
  return text.split(/(\*\*[^*]+\*\*|\[\d+\])/).filter(Boolean).map(part => {
    if (part.startsWith("**")) return html`<b>${part.slice(2, -2)}</b>`;
    const m = /^\[(\d+)\]$/.exec(part);
    if (!m) return part;
    const n = +m[1];
    return html`<button class="cite ${hot === n ? "hot" : ""}" aria-label="Source ${n}" title="Show the fact and its quotes"
      onMouseEnter=${() => setHot(n)} onMouseLeave=${() => setHot(null)} onFocus=${() => setHot(n)} onBlur=${() => setHot(null)}
      onClick=${() => { const el = document.getElementById(`ev-${turn}-${n}`); if (el) { el.scrollIntoView({ block: "nearest", behavior: "smooth" }); el.classList.remove("flash"); void el.offsetWidth; el.classList.add("flash"); } }}>${n}</button>`;
  });
}
function Prose({ text, ...rest }) {
  const blocks = [];
  for (const line of (text || "").split("\n")) {
    if (!line.trim()) continue;
    if (line.startsWith("- ")) { const last = blocks[blocks.length - 1]; if (last && last.list) last.list.push(line.slice(2)); else blocks.push({ list: [line.slice(2)] }); }
    else blocks.push({ p: line });
  }
  return blocks.map(b => b.list ? html`<ul>${b.list.map(x => html`<li><${Inline} text=${x} ...${rest}/></li>`)}</ul>` : html`<p><${Inline} text=${b.p} ...${rest}/></p>`);
}

// ---- how the question was read ------------------------------------------------------------------------------
const SOURCE = { question: "read from your question", "time bar": "from the time bar at the top", you: "set by you", default: "nothing else was asked for" };
function ScopeChip({ axis, value, onAsk }) {
  const [open, setOpen] = useState(false), [v, setV] = useState("");
  const ref = useRef();
  useOutside(ref, useCallback(() => setOpen(false), []));
  const world = axis === "valid";
  const moved = !!(value.at || value.from || value.to);
  const label = world ? (value.at ? day(value.at) : value.label) : value.at ? day(value.at) : value.from ? value.label : "now";
  const why = SOURCE[value.source] || value.source;
  return html`<span class="scope-chip ${moved ? "moved" : ""}" ref=${ref}>
    <button aria-expanded=${open} onClick=${() => { setV(value.at ? value.at.slice(0, 10) : ""); setOpen(!open); }} title=${world ? "The day in the world this answer is about" : "The moment of our knowledge this answer is read from"}>
      ${world ? html`<svg width="13" height="13" viewBox="0 0 14 14" aria-hidden="true"><circle cx="7" cy="7" r="5.6" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M1.6 7h10.8M7 1.4c-2.6 2.9-2.6 8.3 0 11.2M7 1.4c2.6 2.9 2.6 8.3 0 11.2" fill="none" stroke="currentColor" stroke-width="1.2"/></svg>`
        : html`<svg width="13" height="13" viewBox="0 0 14 14" aria-hidden="true"><path d="M2 2.5h7.2a2.3 2.3 0 0 1 2.3 2.3v7H4.3A2.3 2.3 0 0 1 2 9.5z" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M4.6 5.4h4.2M4.6 7.8h2.8" stroke="currentColor" stroke-width="1.2"/></svg>`}
      <span class="ak-k">${world ? "World" : "Known"}</span><b>${label}</b></button>
    ${open && html`<div class="scope-pop panel">
      <b>${world ? "The day in the world" : "What we knew by the end of"}</b>
      <span class="faint small">${world ? "Facts are read as they held on this day." : "Facts are read as the knowledge base held them then, before later sources and corrections."} Now: ${label}, ${why}.</span>
      <input class="field" type="date" value=${v} onInput=${e => setV(e.target.value)} aria-label=${world ? "Day in the world" : "Day of knowledge"}/>
      <div class="row"><button class="btn sm primary" disabled=${!v} onClick=${() => { setOpen(false); onAsk(axis, v); }}>Ask again for this day</button>
        ${moved && html`<button class="btn sm" onClick=${() => { setOpen(false); onAsk(axis, ""); }}>Ask again for now</button>`}</div>
    </div>`}
  </span>`;
}

function Reading({ a, onRescope }) {
  const i = a.interpretation;
  return html`<div class="reading" aria-label="How the question was read">
    <span class="ak-lbl">Read as</span>
    ${i.entities.map(e => html`<a class="tok ent" href=${href("entities", e.id)} title="Entity${e.class ? " of class " + e.class : ""}${i.carried ? ", carried over from the question before" : ""}">${e.name}</a>`)}
    ${i.properties.map(p => html`<a class="tok prop" href=${href("ontology", p.id)} title="Property in the schema">${p.label}</a>`)}
    ${i.classes.map(c => html`<a class="tok cls" href=${href("ontology", c.id)} title="Class in the schema">${c.label}</a>`)}
    ${i.filter && html`<span class="tok">${i.filter.label}</span>`}
    ${i.intent !== "lookup" && html`<span class="tok">${i.intent === "history" ? "over time" : "what changed"}</span>`}
    ${!i.entities.length && !i.properties.length && !i.classes.length && html`<span class="faint small">no entity or property recognised</span>`}
    <span class="grow"></span>
    <${ScopeChip} axis="valid" value=${i.valid} onAsk=${onRescope}/>
    <${ScopeChip} axis="known" value=${i.known} onAsk=${onRescope}/>
  </div>`;
}

// ---- the answer inside its timeline ----------------------------------------------------------------------------
function Strip({ tl, hot, setHot }) {
  const box = useRef(), [w, setW] = useState(620);
  useEffect(() => { const f = () => box.current && setW(Math.max(320, box.current.clientWidth)); f(); addEventListener("resize", f); return () => removeEventListener("resize", f); }, []);
  const bars = tl.lanes.flatMap(l => l.bars), now = ms(tl.today), at = ms(tl.at);
  let lo = Math.min(...bars.map(b => ms(b.valid_from) ?? ms(b.valid_to)), at ?? now), hi = Math.max(now, at ?? now, ...bars.map(b => ms(b.valid_to) ?? ms(b.valid_from)));
  hi = Math.min(hi, Math.max(...bars.map(b => ms(b.valid_to) ?? ms(b.valid_from)), at ?? 0) + 75 * DAY);   // do not let a long quiet stretch up to today squeeze the bars
  const pad = Math.max(6 * DAY, (hi - lo) * 0.04); lo -= pad; hi += pad;
  const L = 112, R = 10, x = v => L + (v - lo) * (w - L - R) / Math.max(1, hi - lo), row = 24;
  const ticks = []; { const d = new Date(lo); d.setUTCDate(1); d.setUTCHours(0, 0, 0, 0); const step = Math.max(1, Math.ceil((hi - lo) / DAY / 30 / Math.max(2, Math.floor(w / 96))));
    for (let k = 0; k < 200 && d.getTime() <= hi; k++) { if (d.getTime() >= lo) ticks.push(d.getTime()); d.setUTCMonth(d.getUTCMonth() + step); } }
  let y = 18; const rows = [];
  for (const l of tl.lanes) { const tracks = [];
    for (const b of l.bars) { const s = ms(b.valid_from) ?? lo, e = ms(b.valid_to) ?? hi; let k = tracks.findIndex(end => end <= s); if (k < 0) { k = tracks.length; tracks.push(0); } tracks[k] = e; b._k = k; }
    rows.push({ l, y, n: tracks.length }); y += tracks.length * row + 6; }
  return html`<figure class="strip" ref=${box}>
    <svg width=${w} height=${y + 14} role="img" aria-label="The answer on a timeline of the days of the world">
      ${ticks.map(v => html`<g><line x1=${x(v)} x2=${x(v)} y1="13" y2=${y} class="ak-grid"/><text x=${x(v) + 3} y="9" class="ak-tick">${MON[new Date(v).getUTCMonth()]} ${String(new Date(v).getUTCFullYear()).slice(2)}</text></g>`)}
      ${rows.map(({ l, y: ry }) => html`<g>
        <text x="0" y=${ry + 15} class="ak-lane"><title>${l.subject}: ${l.property}</title>${l.property.length > 16 ? l.property.slice(0, 15) + "…" : l.property}</text>
        ${l.bars.map(b => { const x1 = x(ms(b.valid_from) ?? lo), x2 = x(Math.min(ms(b.valid_to) ?? hi, hi)), bw = Math.max(3, x2 - x1 - 1), by = ry + b._k * row, room = Math.floor((bw - 8) / 6.4);
          return html`<g class="ak-bar ${b.cited ? "cited" : ""} ${b.stance !== "asserted" ? "neg" : ""} ${b.valid_to ? "" : "open"}">
            <title>${b.stance === "negated" ? "Denied: " : ""}${b.value}, ${span(b)}</title>
            <rect x=${x1} y=${by + 2} width=${bw} height=${row - 6} rx="3"/>
            ${room >= 3 && html`<text x=${x1 + 5} y=${by + 15}>${b.value.length > room ? b.value.slice(0, room - 1) + "…" : b.value}</text>`}</g>`; })}</g>`)}
      ${now >= lo && now <= hi && html`<g><line x1=${x(now)} x2=${x(now)} y1="13" y2=${y} class="ak-now"/><text x=${x(now) - 3} y=${y + 11} class="ak-tick" text-anchor="end">today</text></g>`}
      ${at && html`<g><line x1=${x(at)} x2=${x(at)} y1="13" y2=${y} class="asked"/><text x=${x(at) + 4} y=${y + 11} class="ak-tick asked">asked: ${day(tl.at)}</text></g>`}
    </svg>
    <figcaption class="faint small">${tl.lanes[0].subject} along the days of the world${tl.known_at ? `, as known on ${day(tl.known_at)}` : ""}. Solid bars are the facts this answer cites.</figcaption>
  </figure>`;
}

// ---- one cited fact with its quotes -----------------------------------------------------------------------------
const ROLE = { today: "today", context: "nearest on record" };
function Evidence({ c, turn, hot, setHot }) {
  const [hist, setHist] = useState(false);
  if (c.kind === "passage") return html`<li class="ev passage ${hot === c.n ? "hot" : ""}" id=${`ev-${turn}-${c.n}`} onMouseEnter=${() => setHot(c.n)} onMouseLeave=${() => setHot(null)}>
    <span class="ak-n">${c.n}</span><div><div class="head"><b>${c.text}</b><span class="role">source text, not a fact</span></div>
      ${c.evidence.map(e => html`<${Quote} ev=${e}/>`)}</div></li>`;
  return html`<li class="ev ${c.role} ${hot === c.n ? "hot" : ""}" id=${`ev-${turn}-${c.n}`} onMouseEnter=${() => setHot(c.n)} onMouseLeave=${() => setHot(null)}>
    <span class="ak-n">${c.n}</span>
    <div>
      <div class="head"><span class="triple">
        ${c.subject ? html`<a class="name" href=${href("entities", c.subject.id)}>${c.subject.name}</a>` : html`<span class="faint">unknown</span>`}
        <a class="p" href=${href("ontology", c.property.id)}>${c.property.label}</a>
        ${c.object ? html`<a class="name" href=${href("entities", c.object.id)}>${c.object.name}</a>` : html`<span class="v">${c.value}</span>`}
        ${c.stance && c.stance !== "asserted" && html`<span class="tag ${c.stance}">${c.stance === "negated" ? "denied" : c.stance}</span>`}</span>
        ${ROLE[c.role] && html`<span class="role">${ROLE[c.role]}</span>`}</div>
      <div class="meta small">
        <span title="When this held in the world">${span(c)}</span>
        ${c.learned_at && html`<span class="faint" title="When the knowledge base first held this fact">learned ${day(c.learned_at)}</span>`}
        <${Status} status=${c.review}/><${Conf} value=${c.confidence}/>
        ${c.state === "pending" && html`<span class="tag">held for review</span>`}
      </div>
      ${c.evidence.length ? c.evidence.map(e => html`<${Quote} ev=${{ ...e, context: null }} factId=${c.id}/>`) : html`<p class="faint small" style="margin-top:4px">A person entered this fact; it has no source quote.</p>`}
      <div class="acts small">
        ${c.evidence_count > c.evidence.length && html`<span class="faint">${c.evidence_count - c.evidence.length} more ${c.evidence_count - c.evidence.length === 1 ? "quote" : "quotes"}</span>`}
        <button class="link" onClick=${() => setHist(true)}>Every belief we held about this</button>
        <a class="link" href=${href("item", "fact/" + c.id).replace("%2F", "/")}>Open the fact</a></div>
    </div>
    ${hist && html`<${FactHistory} id=${c.id} onClose=${() => setHist(false)}/>`}
  </li>`;
}

// ---- one question and its answer ---------------------------------------------------------------------------------
function Turn({ t, onAsk, last }) {
  const [hot, setHot] = useState(null), [trace, setTrace] = useState(false);
  const ref = useRef();
  useEffect(() => { if (last && ref.current) ref.current.scrollIntoView({ block: t.a ? "nearest" : "end", behavior: "smooth" }); }, [last, !!t.a]);
  const a = t.a;
  const rescope = (axis, v) => { const i = a.interpretation; const next = { world: i.valid.at || "now", known: i.known.at || "now" };
    if (axis === "valid") next.world = v || "now";
    else { next.known = v || "now"; if (String(i.valid.source).startsWith("same day") || !i.valid.at) next.world = v || "now"; }   // the world on the day of the knowledge
    onAsk(t.q, next); };
  const moveAll = () => { const i = a.interpretation; timeView.set({ valid_at: i.valid.at || "", tx_at: i.known.at || "" }); toast("Every screen now shows this point in time. The clock in the top bar goes back to now."); };
  const copy = () => { const text = `${t.q}\n\n${a.answer.replace(/\*\*/g, "")}${a.compare ? "\n\nToday: " + a.compare.text.replace(/\*\*/g, "") : ""}\n\n` +
    a.citations.map(c => `[${c.n}] ${c.text}${c.kind === "fact" ? ` (${span(c)})` : ""}\n` + c.evidence.map(e => `    “${e.quote}” (${e.doc_title})`).join("\n")).join("\n");
    navigator.clipboard.writeText(text).then(() => toast("Answer and sources copied"), () => toast("Could not copy", true)); };
  return html`<article class="ak-turn" ref=${ref}>
    <h2 class="q"><span class="ak-who" aria-hidden="true">Q</span>${t.q}</h2>
    ${t.error && html`<div class="panel empty err"><b>That did not work</b>${t.error}</div>`}
    ${!a && !t.error && html`<div class="panel ans loading" aria-busy="true"><div class="sk w60"></div><div class="sk w90"></div><div class="sk w40"></div><span class="faint small">Reading the graph</span></div>`}
    ${a && html`<div class="ak-cols ${a.citations.length ? "" : "solo"}">
      <section class="panel ans ${a.status}">
        <${Reading} a=${a} onRescope=${rescope}/>
        <div class="prose"><${Prose} text=${a.answer} turn=${t.id} hot=${hot} setHot=${setHot}/></div>
        ${a.ambiguous.length > 0 && html`<div class="pick">${a.ambiguous[0].options.map(o => html`<button class="btn" onClick=${() => onAsk(t.q.replace(a.ambiguous[0].text, o.name))}>
          <b>${o.name}</b><span class="faint small">${o.class || ""}</span></button>`)}</div>`}
        ${a.interpretation.entity_list && html`<div class="pick">${a.interpretation.entity_list.map(e => html`<a class="btn sm" href=${href("entities", e.id)}>${e.name}</a>`)}</div>`}
        ${a.more && html`<p class="small"><a class="link" href=${a.more.entity_id ? href("entities", a.more.entity_id) : href("facts", null, { property_id: a.more.property_id })}>And ${a.more.count} more. See them all</a></p>`}
        ${a.compare && html`<div class="ak-today ${a.compare.same ? "same" : ""}"><span class="ak-lbl">Today</span><div><${Prose} text=${a.compare.text} turn=${t.id} hot=${hot} setHot=${setHot}/></div></div>`}
        ${a.timeline && html`<${Strip} tl=${a.timeline} hot=${hot} setHot=${setHot}/>`}
        ${a.notes.map(n => html`<p class="note small">${n}</p>`)}
        ${a.writer_note && html`<p class="note small">${a.writer_note}</p>`}
        ${t.rewriting && html`<p class="note small rewriting" aria-busy="true">Claude is wording this answer from the same facts</p>`}
        <footer class="small">
          <span class="grounded" title="Every statement above carries the number of a fact on record">${a.stats.facts ? html`<svg width="13" height="13" viewBox="0 0 14 14" aria-hidden="true"><path d="M2.5 7.4l3 3 6-6.6" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>
            ${a.stats.facts} ${a.stats.facts === 1 ? "fact" : "facts"}, ${a.stats.quotes} ${a.stats.quotes === 1 ? "quote" : "quotes"} from ${a.stats.sources} ${a.stats.sources === 1 ? "source" : "sources"}` : "No fact cited"}</span>
          <span class="faint">${a.writer === "claude" ? `worded by Claude${a.cost_usd ? ` ($${a.cost_usd.toFixed(4)})` : ""}` : "written by rules, no model"} in ${a.stats.took_ms < 1000 ? Math.round(a.stats.took_ms) + " ms" : (a.stats.took_ms / 1000).toFixed(1) + " s"}</span>
          <span class="grow"></span>
          ${(a.interpretation.valid.at || a.interpretation.known.at) && html`<button class="link" onClick=${moveAll} title="Move every screen of the workbench to this point in time">Open the workbench at this point</button>`}
          <button class="link" aria-expanded=${trace} onClick=${() => setTrace(!trace)}>How this was found</button>
          <button class="link" onClick=${copy}>Copy</button>
        </footer>
        ${trace && html`<ol class="trace small">
          <li><b>Understood</b> ${a.interpretation.entities.length} ${a.interpretation.entities.length === 1 ? "entity" : "entities"}, ${a.interpretation.properties.length} ${a.interpretation.properties.length === 1 ? "property" : "properties"};
            world: ${a.interpretation.valid.label} (${SOURCE[a.interpretation.valid.source] || a.interpretation.valid.source}); knowledge: ${a.interpretation.known.label} (${SOURCE[a.interpretation.known.source] || a.interpretation.known.source})</li>
          ${a.stats.reads.map(r => html`<li><b>${r.step === "facts" ? "Read facts" : r.step === "hybrid search" ? "Hybrid search" : "Read versions"}</b>
            ${r.step === "facts" ? ` ${r.entity_id ? "of one entity" : r.property_id ? "of one property" : r.class_id ? "of one class" : "of the whole graph"}, world ${r.valid_at ? day(r.valid_at) : "any day"}, known ${r.tx_at ? day(r.tx_at) : "now"}` : ""}
            ${r.retrievers ? " " + r.retrievers.map(x => `${x.retriever} ${x.hits}`).join(", ") + ", fused by rank" : ""}: ${r.found} found${r.ms != null ? ` in ${r.ms} ms` : ""}</li>`)}
          <li><b>Answered from</b> ${a.stats.engine === "elasticsearch" ? "the Elasticsearch read models" : "the in-process read side"}; ${a.citations.length} cited</li></ol>`}
      </section>
      ${a.citations.length > 0 && html`<aside class="evs" aria-label="The facts this answer rests on"><h3>Rests on</h3>
        <ol>${a.citations.map(c => html`<${Evidence} c=${c} turn=${t.id} hot=${hot} setHot=${setHot} key=${c.n}/>`)}</ol></aside>`}
    </div>`}
    ${a && last && a.followups.length > 0 && html`<div class="follow"><span class="faint small">Ask next</span>${a.followups.map(f => html`<button class="btn sm" onClick=${() => onAsk(f)}>${f}</button>`)}</div>`}
  </article>`;
}

// ---- the screen ----------------------------------------------------------------------------------------------------
function Welcome({ onAsk, s }) {
  return html`<div class="welcome">
    <h1>Ask the graph</h1>
    <p class="lede">Ask in your own words. The answer is made only of facts on record, each with the sentence it came from, and it can look back: at a day in the world, or at what we believed on a day.</p>
    <ol class="how" aria-label="How an answer is made">
      <li><b>Reads the question</b><span>Finds the entities and properties you name, and the time you mean on each axis.</span></li>
      <li><b>Reads the graph at that point</b><span>The same facts every screen shows, as they held then and as we knew them then.</span></li>
      <li><b>Cites every statement</b><span>Each sentence carries the number of a fact; each fact shows its source quotes.</span></li>
    </ol>
    ${s.data && s.data.questions.length > 0 && html`<div class="starters">${s.data.questions.map(x => html`<button onClick=${() => onAsk(x.q)}><span class="grp">${x.group}</span><span class="txt">${x.q}</span></button>`)}</div>`}
    ${s.data && !s.data.questions.length && html`<div class="panel empty"><b>The graph is empty</b>Load sources first; then questions about them can be answered here.</div>`}
  </div>`;
}

export function AskView({ query }) {
  const [turns, setTurns] = useState(load);
  const [text, setText] = useState("");
  const [writer, setWriter] = useState(writerPref.get());
  const info = useData(() => api("/ask/suggest"), []);
  const llm = info.data ? info.data.writer : null;
  const input = useRef(), seq = useRef(turns.length), live = useRef(turns);
  live.current = turns;
  useEffect(() => save(turns), [turns]);
  useEffect(() => { input.current && input.current.focus(); }, []);
  const patch = (id, p) => setTurns(ts => ts.map(t => (t.id === id ? { ...t, ...p } : t)));

  const ask = useCallback(async (q, scope) => {
    q = (q || "").trim(); if (!q) return;
    const id = `${Date.now().toString(36)}${++seq.current}`;
    const prev = [...live.current].reverse().find(t => t.a && t.a.context.entity_ids.length), ctx = prev ? prev.a.context : null;
    setTurns(ts => [...ts, { id, q }]);
    setText("");
    const params = { q, entities: ctx ? ctx.entity_ids.join(",") : "", properties: ctx ? ctx.property_ids.join(",") : "", ...(scope || {}) };
    try {
      const a = await api("/ask", { params });
      const useModel = writerPref.get() === "claude" && a.citations.length > 0 && a.status !== "none";
      patch(id, { a, rewriting: useModel });
      if (useModel) {
        try { patch(id, { a: await api("/ask", { params: { ...params, mode: "claude" } }), rewriting: false }); }
        catch (e) { patch(id, { rewriting: false }); toast(e.message, true); }
      }
    } catch (e) { patch(id, { error: e.message || "The service did not answer." }); }
  }, []);
  useEffect(() => { if (query && query.q) { ask(query.q); history.replaceState(null, "", href("ask")); } }, []);
  const keys = e => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask(text); }
    else if (e.key === "ArrowUp" && !text && turns.length) { e.preventDefault(); setText(turns[turns.length - 1].q); }
  };
  const pickWriter = w => { if (w === "claude" && llm && !llm.available) return toast(llm.why, true); writerPref.set(w); setWriter(w); };
  const grow = el => { if (el) { el.style.height = "auto"; el.style.height = Math.min(160, el.scrollHeight) + "px"; } };
  useEffect(() => grow(input.current), [text]);
  return html`<div class="ask">
    ${turns.length === 0 ? html`<${Welcome} onAsk=${ask} s=${info}/>` : html`<div class="page-head"><div><h1>Ask</h1>
        <p class="lede">Answers are made only of facts on record. Select a number to see the fact and the words it came from.</p></div>
      <span class="grow"></span><button class="btn" onClick=${() => { setTurns([]); input.current.focus(); }}>New conversation</button></div>`}
    <div class="ak-thread">${turns.map((t, k) => html`<${Turn} t=${t} key=${t.id} onAsk=${ask} last=${k === turns.length - 1}/>`)}</div>
    <form class="composer panel" onSubmit=${e => { e.preventDefault(); ask(text); }}>
      <textarea ref=${input} rows="1" value=${text} placeholder=${turns.length ? "Ask a follow-up, for example “and in June?”" : "Ask about an entity, a property, a day, or what we believed on a day"} aria-label="Your question"
        onInput=${e => setText(e.target.value)} onKeyDown=${keys}></textarea>
      <div class="ak-bar">
        <div class="seg sm" role="group" aria-label="Who words the answer">
          <button type="button" aria-pressed=${writer === "rules"} onClick=${() => pickWriter("rules")} title="Sentences are assembled from the facts by rules. No model, no cost, the same answer every time.">Rules, free</button>
          <button type="button" aria-pressed=${writer === "claude"} class=${llm && !llm.available ? "off" : ""} onClick=${() => pickWriter("claude")}
            title=${llm && llm.available ? `Claude (${llm.model}) words the answer from the same numbered facts. Spent so far: $${llm.spent_usd} of $${llm.budget_usd}.` : (llm && llm.why) || "A model words the answer from the same facts."}>Claude</button></div>
        <span class="faint small ak-hint">${timeView.active() ? "Following the time bar unless your question names a time. " : ""}Enter to ask, Shift+Enter for a new line</span>
        <span class="grow"></span>
        <button class="btn primary" disabled=${!text.trim()}>Ask</button>
      </div>
    </form>
  </div>`;
}
