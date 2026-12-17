// Sources: the documents the agents read. Evidence is highlighted in place, so a fact can always be
// checked against the words around it.
import { html, useState, useEffect, useRef, useMemo, useCallback, api, act, useData, Loading, Pager, Modal, bus, href, go, plural, reviewer, StatusPicker } from "./ui.js";
import { AddFiles, RecentUploads, fileKind } from "./uploads.js";
import { Triple, FactBody } from "./facts.js";

const TYPE = { transcript: "Call transcript", page: "Wiki page" };
// A source that was added by hand says what kind of file it was.
const typeOf = x => { const up = /^upload:/.test(x.source_ref || ""); return up && x.source_type === "page" ? fileKind(x.source_ref) : (TYPE[x.source_type] || x.source_type) + (up ? ` (${fileKind(x.source_ref)})` : ""); };

export function SourcesView({ query }) {
  const q = { q: "", source_type: "", offset: 0, ...query };
  const set = patch => go("sources", null, { ...q, offset: 0, ...patch });
  const limit = 40;
  const state = useData(() => api("/ui/documents", { params: { ...q, limit } }), [JSON.stringify(q)]);
  const [text, setText] = useState(q.q);
  useEffect(() => setText(q.q), [q.q]);
  return html`<div>
    <div class="page-head"><div class="grow"><h1>Sources</h1><p class="lede">The transcripts, pages and files the agents read. Open one to see exactly which words each fact came from.</p></div>
      <${AddFiles}/></div>
    <div class="dropzone"><svg width="22" height="22" viewBox="0 0 44 44" aria-hidden="true"><path d="M12 5h14l8 8v26H12z" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linejoin="round"/><path d="M23 34V20m-6 6 6-6 6 6" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"/></svg>
      <span><b>Drop files anywhere on this window to add them.</b> PDF, Word, slides, Markdown, text, web pages and call transcripts are read and extracted right away; you correct the result afterwards.</span></div>
    <${RecentUploads}/>
    <div class="toolbar">
      <form onSubmit=${e => { e.preventDefault(); set({ q: text }); }}><input class="field" style="width:280px" placeholder="Search the text of every source" value=${text} onInput=${e => setText(e.target.value)}/></form>
      <div class="seg">${[["", "All"], ["transcript", "Calls"], ["page", "Pages"]].map(([k, l]) => html`<button aria-pressed=${q.source_type === k} onClick=${() => set({ source_type: k })}>${l}</button>`)}</div>
    </div>
    <div class="panel"><${Loading} state=${state}>${d => d.items.length ? html`<table class="list">
      <thead><tr><th>Title</th><th>Type</th><th>Date</th><th class="r">Facts</th><th class="r">Entities</th></tr></thead>
      <tbody>${d.items.map(x => html`<tr key=${x.id}><td><a class="name" href=${href("sources", x.id, q.q ? { find: q.q } : null)}>${x.title}</a>
          ${x.snippet && html`<div class="dim" style="font:15px/1.4 var(--read)">…${x.snippet}…</div>`}</td>
        <td class="dim">${typeOf(x)}</td><td class="dim num">${x.date || ""}</td><td class="r num">${x.facts}</td><td class="r num">${x.entities}</td></tr>`)}</tbody></table>`
      : html`<div class="empty"><b>${q.q ? `No source contains “${q.q}”` : "No sources yet"}</b>${q.q ? "Try a shorter phrase." : "Drop files on this window, or choose them with Add files. They are read and extracted right away."}</div>`}<//></div>
    ${state.data && html`<${Pager} total=${state.data.total} offset=${+q.offset} limit=${limit} noun="source" onChange=${o => go("sources", null, { ...q, offset: o })}/>`}
  </div>`;
}

// Cut [start, end) of the body into runs that share the same set of annotations.
function pieces(doc, start, end, classHue, opts) {
  const cuts = new Set([start, end]);
  const ev = opts.facts ? doc.evidence.filter(e => e.end > start && e.start < end) : [];
  const ms = opts.entities ? doc.mentions.filter(m => m.end > start && m.start < end) : [];
  ev.forEach(e => { cuts.add(Math.max(start, e.start)); cuts.add(Math.min(end, e.end)); });
  ms.forEach(m => { cuts.add(Math.max(start, m.start)); cuts.add(Math.min(end, m.end)); });
  const pts = [...cuts].sort((a, b) => a - b);
  const out = [];
  for (let i = 0; i < pts.length - 1; i++) {
    const a = pts[i], b = pts[i + 1];
    const e = ev.filter(x => x.start <= a && x.end >= b), m = ms.find(x => x.start <= a && x.end >= b);
    out.push({ a, b, text: doc.body.slice(a, b), facts: [...new Set(e.flatMap(x => x.facts))], span: e[0] && [e[0].start, e[0].end], mention: m, hue: m && classHue[m.class_id] });
  }
  return out;
}

function Passage({ doc, start, end, classHue, opts, active, onFacts }) {
  return pieces(doc, start, end, classHue, opts).map(p => {
    let node = p.text;
    if (p.mention) node = html`<a class="m" style="--mc:${p.hue}" href=${href("entities", p.mention.entity_id)} title=${p.mention.name} onClick=${e => e.stopPropagation()}>${node}</a>`;
    if (p.facts.length) { const on = p.facts.some(f => active.has(f)); node = html`<mark class=${on ? "on" : ""} data-facts=${p.facts.join(" ")} onClick=${() => onFacts(p.facts)}>${node}</mark>`; }
    return node;
  });
}

// The body of one document. Transcripts read as turns, pages as headed sections.
export function Reader({ doc, classHue, opts, active, onFacts }) {
  const P = (s, e) => html`<${Passage} doc=${doc} start=${s} end=${e} classHue=${classHue} opts=${opts} active=${active} onFacts=${onFacts}/>`;
  if (doc.source_type === "transcript") {
    const turns = doc.segments.filter(s => s.kind === "turn");
    return html`<div class="reader">${turns.map(t => html`<div class="turn ${t.role || ""}"><div class="who"><b>${t.speaker}</b>${t.t_start || ""}</div><div>${P(t.start, t.end)}</div></div>`)}</div>`;
  }
  // a page: walk the body line by line so offsets stay exact, grouping markdown table lines into tables
  const out = [];
  let pos = 0, table = null;
  for (const line of doc.body.split("\n")) {
    const a = pos, b = pos + line.length; pos = b + 1;
    if (line.trim().startsWith("|")) {
      if (/^\|[\s|:-]+\|?$/.test(line.trim())) continue;
      const bars = []; for (let i = 0; i < line.length; i++) if (line[i] === "|") bars.push(i);
      if (bars[bars.length - 1] !== line.trimEnd().length - 1) bars.push(line.length);
      const cells = bars.slice(0, -1).map((p, k) => { let s = p + 1, e = bars[k + 1]; while (s < e && line[s] === " ") s++; while (e > s && line[e - 1] === " ") e--; return [a + s, a + e]; });
      if (!table) { table = []; out.push({ table }); }
      table.push(cells);
      continue;
    }
    table = null;
    if (!line.trim()) continue;
    const h = line.match(/^(#+)\s+/);
    out.push(h ? { heading: [a + h[0].length, b] } : { para: [a, b] });
  }
  return html`<div class="reader">${out.map(x => x.heading ? html`<h2>${P(...x.heading)}</h2>` : x.para ? html`<p style="margin:0 0 8px">${P(...x.para)}</p>`
    : html`<table><tbody>${x.table.map((row, i) => html`<tr>${row.map(c => i === 0 ? html`<th>${P(...c)}</th>` : html`<td>${P(...c)}</td>`)}</tr>`)}</tbody></table>`)}</div>`;
}

export function useClassHue(graph) {
  return useMemo(() => {
    const byId = Object.fromEntries(graph.classes.map(c => [c.id, c]));
    const root = c => { let x = c; const seen = new Set(); while (x.parent && byId[x.parent] && !seen.has(x.id)) { seen.add(x.id); x = byId[x.parent]; } return x.id; };
    const roots = [...new Set(graph.classes.filter(c => c.status === "accepted").map(root))].sort((a, b) => byId[a].label.localeCompare(byId[b].label));
    const hue = Object.fromEntries(roots.map((r, i) => [r, `var(--c${i % 8})`]));
    return { hue: Object.fromEntries(graph.classes.map(c => [c.id, hue[root(c)]])), roots: roots.map(r => ({ id: r, label: byId[r].label, color: hue[r] })) };
  }, [graph]);
}

function scrollToSpan(root, span, factId) {
  if (!root) return;
  const marks = [...root.querySelectorAll("mark")];
  const m = (factId && marks.find(x => x.dataset.facts.split(" ").includes(factId))) || marks[0];
  if (m && (factId || span)) m.scrollIntoView({ block: "center" });
}

export function DocumentView({ id, query, graph }) {
  const state = useData(() => api(`/ui/documents/${id}`), [id]);
  const { hue, roots } = useClassHue(graph);
  const [opts, setOpts] = useState({ facts: true, entities: true });
  const [active, setActive] = useState(new Set(query.fact ? [query.fact] : []));
  const ref = useRef();
  const [removing, setRemoving] = useState(false);
  const remove = () => act(() => api(`/documents/${id}`, { method: "DELETE", params: { reviewer: reviewer() } }), "Source removed. Facts that had no other source were retracted.").then(r => { setRemoving(false); if (r) go("sources"); });
  useEffect(() => { if (state.data && query.fact) setTimeout(() => scrollToSpan(ref.current, null, query.fact), 30); }, [state.data && state.data.id, query.fact]);
  return html`<${Loading} state=${state}>${doc => {
    const order = [...new Set(doc.evidence.flatMap(e => e.facts))];
    const used = new Set(doc.mentions.map(m => m.class_id));
    const shown = active.size ? order.filter(f => active.has(f)) : order;
    return html`<div>
      <div class="crumbs" style="margin-bottom:6px"><a href=${href("sources")}>Sources</a><i>›</i><span>${typeOf(doc)}</span></div>
      <div class="page-head"><div class="grow"><h1>${doc.title}</h1>
        <p class="lede">${doc.meta.date || ""}${doc.meta.participants ? " with " + doc.meta.participants.map(p => p.name).join(" and ") : ""}. ${plural(order.length, "fact")} and ${plural(new Set(doc.mentions.map(m => m.entity_id)).size, "entity", "entities")} came from this source.</p>
        ${doc.meta.upload && html`<p class="small dim" style="margin-top:4px">Added by ${doc.meta.upload.by} as ${doc.meta.upload.name}${doc.meta.pages ? `, ${plural(doc.meta.pages, "page")}` : ""}${doc.revision > 1 ? `, revision ${doc.revision}` : ""}.${" "}${doc.meta.date_source === "document" ? "Dated by the file itself." : doc.meta.date_source === "file" ? "Dated by when the file was last changed." : "Dated by the day it was added."}</p>`}</div>
        <button class="btn danger" onClick=${() => setRemoving(true)}>Remove this source</button></div>
      ${removing && html`<${Modal} title="Remove this source?" onClose=${() => setRemoving(false)}>
        <p>“${doc.title}” leaves the knowledge base. Facts that rest only on it are retracted; facts that other sources also support stay. The history keeps what was known before, so earlier points in time still read the same.</p>
        <div class="row"><button class="btn danger" onClick=${remove}>Remove the source</button><button class="btn quiet" onClick=${() => setRemoving(false)}>Keep it</button></div><//>`}
      <div class="toolbar">
        <label class="btn sm"><input type="checkbox" checked=${opts.facts} onChange=${e => setOpts({ ...opts, facts: e.target.checked })}/><mark style="background:var(--mark);padding:0 4px;border-radius:2px">Evidence for facts</mark></label>
        <label class="btn sm"><input type="checkbox" checked=${opts.entities} onChange=${e => setOpts({ ...opts, entities: e.target.checked })}/>Entities</label>
        ${opts.entities && roots.filter(r => [...used].some(c => hue[c] === r.color)).map(r => html`<span class="small" style="border-bottom:2px solid ${r.color}">${r.label}</span>`)}
      </div>
      <div class="doc">
        <div ref=${ref}><${Reader} doc=${doc} classHue=${hue} opts=${opts} active=${active} onFacts=${f => setActive(new Set(f))}/>
          ${doc.unmapped.length > 0 && html`<div style="margin-top:28px;max-width:68ch"><h3>Heard here but not placed</h3><p class="help">The agents noticed these but the ontology has no place for them. If they matter, add a class or property and run the agents again.</p>
            ${doc.unmapped.map(u => html`<div class="quote" style="cursor:default">“${u.context}”<cite>possible ${u.kind}: ${u.label}</cite></div>`)}</div>`}</div>
        <div class="margin">
          <div class="row" style="margin-bottom:8px"><h3 class="grow">${active.size ? `${plural(shown.length, "fact")} from the selected passage` : "Facts from this source"}</h3>
            ${active.size > 0 && html`<button class="btn sm quiet" onClick=${() => setActive(new Set())}>Show all</button>`}</div>
          ${shown.length === 0 && html`<p class="help">No facts were extracted from this source.</p>`}
          ${shown.map(f => doc.facts[f] && html`<div class="mfact ${active.has(f) ? "on" : ""}" key=${f} onMouseEnter=${() => { const m = ref.current && [...ref.current.querySelectorAll("mark")].filter(x => x.dataset.facts.split(" ").includes(f)); m && m.forEach(x => x.classList.add("on")); }}
              onMouseLeave=${() => { if (!active.has(f)) ref.current && ref.current.querySelectorAll("mark.on").forEach(x => { if (!x.dataset.facts.split(" ").some(i => active.has(i))) x.classList.remove("on"); }); }}
              onClick=${() => { setActive(new Set([f])); scrollToSpan(ref.current, null, f); }}>
            <${FactBody} f=${doc.facts[f]} properties=${graph.properties} quotes=${0}/></div>`)}
        </div>
      </div></div>`; }}<//>`;
}

// Slide-over used everywhere a quote is clicked: the source, scrolled to the quoted words.
export function SourceDrawer({ graph }) {
  const [req, setReq] = useState(null);
  const [doc, setDoc] = useState(null);
  const { hue } = useClassHue(graph);
  const ref = useRef();
  useEffect(() => bus.on("source", r => { setDoc(null); setReq(r); api(`/ui/documents/${r.docId}`).then(setDoc, () => setReq(null)); }), []);
  useEffect(() => { const k = e => e.key === "Escape" && setReq(null); document.addEventListener("keydown", k); const h = () => setReq(null); addEventListener("hashchange", h);
    return () => { document.removeEventListener("keydown", k); removeEventListener("hashchange", h); }; }, []);
  const active = useMemo(() => { if (!req || !doc) return new Set();
    if (req.factId) return new Set([req.factId]);
    return new Set(doc.evidence.filter(e => req.span && e.start < req.span[1] && e.end > req.span[0]).flatMap(e => e.facts)); }, [req, doc]);
  useEffect(() => { if (doc && ref.current) setTimeout(() => { if (!ref.current) return; const m = ref.current.querySelector("mark.on") || ref.current.querySelector("mark"); m && m.scrollIntoView({ block: "center" }); }, 40); }, [doc]);
  if (!req) return null;
  const facts = doc ? [...active].map(f => doc.facts[f]).filter(Boolean) : [];
  return html`<div><div class="drawer-back" onClick=${() => setReq(null)}></div>
    <aside class="drawer" role="dialog" aria-label="Source">
      <header><div class="grow" style="min-width:0"><h2 style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${doc ? doc.title : "Opening the source"}</h2>
          ${doc && html`<span class="dim small">${TYPE[doc.source_type] || doc.source_type}${doc.meta.date ? ", " + doc.meta.date : ""}</span>`}</div>
        ${doc && html`<a class="btn sm" href=${href("sources", doc.id, req.factId ? { fact: req.factId } : null)}>Open the full page</a>`}
        <button class="btn sm quiet" aria-label="Close" onClick=${() => setReq(null)}>Close</button></header>
      <div class="body" ref=${ref}>
        ${facts.length > 0 && html`<div style="margin-bottom:14px;padding-bottom:12px;border-bottom:1px solid var(--line-2)">${facts.slice(0, 3).map(f => html`<div class="row" style="margin-bottom:4px"><span class="grow"><${Triple} f=${f}/></span><${StatusPicker} kind="fact" id=${f.id} status=${f.review} onChanged=${s => { f.review = s; setDoc({ ...doc }); }}/></div>`)}</div>`}
        ${doc ? html`<${Reader} doc=${doc} classHue=${hue} opts=${{ facts: true, entities: false }} active=${active} onFacts=${() => {}}/>` : html`<div class="empty">Loading</div>`}
      </div></aside></div>`;
}
