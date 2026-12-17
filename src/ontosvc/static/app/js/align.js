// Standards: line the learned ontology up with standard vocabularies (schema.org, FIBO, any other that was added).
// The matcher proposes, a person decides, and the export drawer shows exactly what leaves the building.
// Keyboard: J/K walk the list, left/right switch vocabulary, A accept, X reject, N no equivalent, U undo.
import { html, useState, useEffect, useRef, useMemo, api, act, reviewer, useData, Loading, Menu, download, toast, href, go, plural, when, timeView } from "./ui.js";

if (!document.querySelector("link[data-align]")) {
  document.head.appendChild(Object.assign(document.createElement("link"), { rel: "stylesheet", href: "/app/align.css" })).dataset.align = "1";
}

const REL = {
  exactMatch: { sym: "=", verb: "is the same as", short: "Same", help: "Exported as an equivalence a reasoner can use." },
  closeMatch: { sym: "≈", verb: "is nearly the same as", short: "Nearly the same", help: "Close enough to exchange data, with no logical commitment." },
  broadMatch: { sym: "⊂", verb: "is a kind of", short: "A kind of it", help: "Ours is narrower. Exported as a subclass or subproperty." },
  narrowMatch: { sym: "⊃", verb: "is broader than", short: "Broader than it", help: "Ours covers more than the standard term." },
  relatedMatch: { sym: "~", verb: "is related to", short: "Related", help: "Worth a pointer, not a substitute." },
};
const STATE = {
  accepted: ["Accepted", "A person confirmed this mapping. It is exported."],
  suggested: ["Suggested", "The matcher puts this forward. It is not exported until someone accepts it."],
  weak: ["Unsure", "The best candidate is below the bar for a suggestion."],
  no_match: ["No equivalent", "A person said this vocabulary has nothing for it."],
  none: ["Nothing found", "The matcher found no candidate."],
};
const ORDER = ["accepted", "suggested", "weak", "no_match", "none"];
const pct = v => `${Math.round(v * 100)}%`;
const typing = e => e.target.closest("input, textarea, select, [contenteditable]");
const termCache = new Map();
const loadTerm = id => { if (!termCache.has(id)) termCache.set(id, api("/ui/align/term", { params: { id } }).catch(e => { termCache.delete(id); throw e; })); return termCache.get(id); };

function useTerm(id) {
  const [t, set] = useState(null);
  useEffect(() => { let live = true; if (id) loadTerm(id).then(x => live && set(x), () => {}); return () => { live = false; }; }, [id]);
  return t && t.id === id ? t : null;  // never hand back the term of the previous selection
}

const Check = () => html`<svg width="11" height="11" viewBox="0 0 11 11" aria-hidden="true"><path d="M1.5 5.8l2.6 2.6L9.5 2.6" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>`;
const Cross = () => html`<svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true"><path d="M2 2l6 6M8 2L2 8" fill="none" stroke="currentColor" stroke-width="1.8"/></svg>`;

// What a slot shows in the list: the decision if there is one, the proposal otherwise.
function Chip({ slot }) {
  const t = slot.accepted || slot.suggestion;
  if (!t) return html`<span class="al-chip ${slot.state}" title=${STATE[slot.state][1]}>${STATE[slot.state][0]}</span>`;
  return html`<span class="al-chip ${slot.state}" title="${REL[t.relation].short}: ${t.term}. ${STATE[slot.state][1]}">
    <i class="rel" aria-hidden="true">${REL[t.relation].sym}</i><span>${t.label}</span></span>`;
}

function Coverage({ data, onFilter }) {
  const total = data.elements.length;
  return html`<div class="al-cov">${data.vocabularies.map(v => { const c = data.counts[v.id] || {};
    return html`<section class="card" key=${v.id} aria-label="Coverage of ${v.name}">
      <header><b>${v.name}</b><span class="dim small num">${(v.classes + v.properties).toLocaleString()} terms · ${v.license}</span><a href=${v.homepage} target="_blank" rel="noopener">${v.homepage.replace(/^https?:\/\//, "").replace(/\/$/, "")} ↗</a></header>
      <div class="al-bar" role="img" aria-label=${ORDER.map(s => `${c[s] || 0} ${STATE[s][0].toLowerCase()}`).join(", ")}>
        ${ORDER.map(s => c[s] ? html`<button class=${s} style="flex:${c[s]}" title="${c[s]} ${STATE[s][0].toLowerCase()}: show them" onClick=${() => onFilter(s, v.id)}></button>` : null)}</div>
      <div class="al-key">${ORDER.filter(s => c[s]).map(s => html`<span><i class="al-bar ${s}" style="display:inline-block"><i class=${s} style="display:block;width:10px;height:10px"></i></i><b>${c[s]}</b>${STATE[s][0].toLowerCase()}</span>`)}
        <span class="grow"></span><span><b>${pct((c.accepted || 0) / Math.max(1, total))}</b>mapped</span></div>
    </section>`; })}</div>`;
}

// Two ladders and the bridge between them: where ours sits in our hierarchy, where theirs sits in the standard.
function Bridge({ el, term, info, decided, byId }) {
  const ours = [];
  if (el.kind === "class") { let cur = el; const seen = new Set(); while (cur && !seen.has(cur.id)) { seen.add(cur.id); ours.unshift(cur.label); cur = cur.parent && byId[cur.parent.id]; } }
  else ours.push(el.domain ? el.domain.label : "", el.label);
  const theirs = info ? (el.kind === "class" ? info.path.slice(-4).map(p => p.label) : [(info.domains[0] || {}).label || "", info.label]) : [term.label];
  const rel = REL[term.relation] || REL.closeMatch;
  return html`<div class="al-bridge" role="img" aria-label="${el.label} ${rel.verb} ${term.label}">
    <div class="side ours"><span class="cap">Yours</span>${ours.filter(Boolean).map((l, i, a) => html`<span class="node ${i === a.length - 1 ? "leaf" : ""}" style="margin-right:${(a.length - 1 - i) * 12}px">${l}</span>`)}</div>
    <div class="span ${decided ? "" : "dashed"}"><b title=${rel.verb}>${rel.sym}</b></div>
    <div class="side theirs"><span class="cap">${info ? info.vocab_name : ""}</span>${theirs.filter(Boolean).map((l, i, a) => html`<span class="node ${i === a.length - 1 ? "leaf" : ""}" style="margin-left:${i * 12}px">${l}</span>`)}</div>
  </div>`;
}

function Why({ term }) {
  const s = term.signals || {};
  if (term.origin === "human") return html`<p class="help">Chosen by hand${term.decided_by ? ` by ${term.decided_by}` : ""}; the matcher did not propose it.</p>`;
  if (s.inherited) return html`<div><p class="help">Nothing in this vocabulary matches the element itself. The proposal comes from its parent class, so it is offered as “a kind of”.</p>
    <ul class="al-reasons">${(term.why || []).map(w => html`<li>${w}</li>`)}</ul></div>`;
  const rows = [["Name", Math.max(s.name || 0, 0.8 * (s.head || 0)), "How well the names agree, counting aliases", false],
    ["Meaning", s.meaning || 0, "How well the two definitions agree", false],
    ["Structure", s.structure == null ? 0.5 : s.structure, "Whether parent, domain, range and properties fit. The middle means no evidence either way", true]];
  return html`<div><div class="al-why">${rows.map(([l, v, tip, mid]) => html`<span title=${tip}>${l}</span>
      <div class="track ${mid ? "mid" : ""}" role="meter" aria-label=${l} aria-valuemin="0" aria-valuemax="1" aria-valuenow=${v.toFixed(2)}><b style="width:${Math.round(v * 100)}%"></b></div><span class="v">${v.toFixed(2)}</span>`)}</div>
    ${(term.why || []).length ? html`<ul class="al-reasons">${term.why.map(w => html`<li>${w[0].toUpperCase() + w.slice(1)}</li>`)}</ul>` : null}</div>`;
}

function TermSide({ info, term }) {
  if (!info) return html`<div><h3>${term.label}</h3><p class="def none">Loading the definition</p></div>`;
  return html`<div><h3><a class="link" href=${info.iri} target="_blank" rel="noopener" title="Open the definition at ${info.vocab_name}">${term.term} ↗</a></h3>
    <p class="def ${info.comment ? "" : "none"}">${info.comment || "The vocabulary gives no definition."}</p>
    <div class="al-meta">${info.kind === "class"
      ? html`${info.properties.slice(0, 6).map(p => html`<span class="tag" title=${p.id}>${p.label}</span>`)}
          ${info.properties.length ? html`<span>${info.more_properties + Math.max(0, info.properties.length - 6) + info.inherited_properties > 0 ? `and ${(info.more_properties + Math.max(0, info.properties.length - 6) + info.inherited_properties).toLocaleString()} more properties` : ""}</span>`
            : html`<span>${info.inherited_properties ? `${info.inherited_properties.toLocaleString()} inherited properties` : "No properties declared"}</span>`}`
      : html`<span>on</span>${info.domains.length ? info.domains.slice(0, 4).map(d => html`<span class="tag class">${d.label}</span>`) : html`<span class="faint">anything</span>`}
          <span>→</span>${info.ranges.length ? info.ranges.slice(0, 4).map(d => html`<span class="tag class">${d.label}</span>`) : html`<span class="faint">any value</span>`}`}</div></div>`;
}

function OurSide({ el, count }) {
  return html`<div><h3><a class="link" href=${href("ontology", el.id)} title="Open in the ontology">${el.label}</a></h3>
    <p class="def ${el.definition ? "" : "none"}">${el.definition || "No definition yet. Writing one sharpens the matching."}</p>
    <div class="al-meta">${el.aliases.slice(0, 5).map(a => html`<span class="tag">${a}</span>`)}
      ${el.kind === "property" && html`<span>on</span><span class="tag class">${el.domain ? el.domain.label : "?"}</span><span>→</span><span class="tag class">${el.range.label}</span>`}
      ${count != null && html`<span class="num">${plural(count, el.kind === "class" ? "entity" : "fact", el.kind === "class" ? "entities" : "facts")}</span>`}</div></div>`;
}

function Finder({ el, vocab, vocabName, onPick }) {
  const [q, setQ] = useState(""), [rows, setRows] = useState(null);
  const timer = useRef();
  useEffect(() => { setQ(""); setRows(null); }, [el.id, vocab]);
  const type = v => { setQ(v); clearTimeout(timer.current); if (!v.trim()) return setRows(null);
    timer.current = setTimeout(() => api("/ui/align/terms", { params: { q: v, kind: el.kind, vocab } }).then(setRows, () => {}), 160); };
  return html`<div class="al-find"><input class="field" value=${q} placeholder="Search ${vocabName} for another ${el.kind}" aria-label="Search ${vocabName}" onInput=${e => type(e.target.value)}/>
    ${rows && html`<div class="al-cands" style="margin-top:6px">${rows.length ? rows.map(t => html`<button class="al-cand" key=${t.id} onClick=${() => { onPick(t); setQ(""); setRows(null); }}>
      <b>${t.label}</b><span class="al-pct">${t.id.split(":")[0]}</span><small>${t.comment}</small></button>`) : html`<p class="help">No ${el.kind} of ${vocabName} matches “${q}”.</p>`}</div>`}</div>`;
}

function Detail({ data, el, vocab, setVocab, count, byId, decide, pick, setPick, rel, setRel }) {
  const slot = el.slots[vocab], voc = data.vocabularies.find(v => v.id === vocab);
  const shown = pick || slot.accepted || slot.suggestion || slot.alternatives[0] || null;
  const info = useTerm(shown && shown.term);
  const relation = rel || (shown && shown.relation) || "closeMatch";
  const isAccepted = shown && slot.accepted && slot.accepted.term === shown.term;
  const isRejected = shown && slot.rejected.some(r => r.term === shown.term);
  const others = [...(slot.accepted && (!shown || shown.term !== slot.accepted.term) ? [slot.accepted] : []), ...(slot.suggestion ? [slot.suggestion] : []), ...slot.alternatives]
    .filter(c => !shown || c.term !== shown.term);
  const stateOfShown = isAccepted ? "accepted" : isRejected ? "rejected" : pick ? "picked" : slot.state;
  return html`<aside class="al-detail" aria-label="Mapping of ${el.label}">
    <div class="al-tabs" role="tablist">${data.vocabularies.map(v => html`<button role="tab" aria-selected=${v.id === vocab} onClick=${() => setVocab(v.id)}>
      <i class="al-dot ${el.slots[v.id].state}"></i>${v.name}</button>`)}</div>
    ${shown ? html`
      <div class="al-sentence"><span class="ours">${el.label}</span>
        <${Menu} left button=${(open, toggle) => html`<button class="relbtn" aria-haspopup="menu" aria-expanded=${open} onClick=${toggle} title="Change how the two relate">${REL[relation].verb}</button>`}>
          ${data.relations.map(r => html`<button class="plain" role="menuitem" onClick=${() => isAccepted ? decide(el, vocab, "accept", shown.term, r.id) : setRel(r.id)}>
            <b>${REL[r.id].sym}  ${REL[r.id].verb}${r.id === relation ? " (now)" : ""}</b><small>${REL[r.id].help}</small></button>`)}<//>
        <a class="theirs" href=${shown.iri} target="_blank" rel="noopener">${shown.label}</a></div>
      <div class="al-state">
        ${stateOfShown === "accepted" && html`<span class="al-chip accepted"><${Check}/><span>Accepted${shown.decided_by ? ` by ${shown.decided_by}` : ""}</span></span>${shown.decided_at && html`<span>${when(shown.decided_at)}</span>`}`}
        ${stateOfShown === "rejected" && html`<span class="al-chip weak"><${Cross}/><span>Rejected${shown.decided_by ? ` by ${shown.decided_by}` : ""}</span></span>`}
        ${stateOfShown === "picked" && html`<span class="al-chip weak"><span>${pick.status ? "Another candidate" : "Your pick"}, not saved yet</span></span>${pick.confidence != null && html`<span><b class="num" style="color:var(--ink)">${pct(pick.confidence)}</b> confidence</span>`}`}
        ${(stateOfShown === "suggested" || stateOfShown === "weak") && html`<span class="al-chip ${stateOfShown}"><span>${STATE[stateOfShown][0]} by the matcher</span></span>`}
        ${!isAccepted && shown.confidence != null && shown.origin !== "human" && !pick && html`<span title="The estimated chance that a reviewer accepts this, fitted on a labelled set"><b class="num" style="color:var(--ink)">${pct(shown.confidence)}</b> confidence</span>`}
        ${slot.state === "no_match" && html`<span>Marked as having no equivalent${slot.no_match.by ? ` by ${slot.no_match.by}` : ""}.</span>`}
      </div>
      <${Bridge} el=${el} term=${{ ...shown, relation }} info=${info} decided=${isAccepted} byId=${byId}/>
      <div class="al-two"><${OurSide} el=${el} count=${count}/><${TermSide} info=${info} term=${shown}/></div>
      <div class="al-actions">
        ${isAccepted ? html`<button class="btn" onClick=${() => decide(el, vocab, "reset")}>Undo<kbd>U</kbd></button>`
          : html`<button class="btn primary" onClick=${() => decide(el, vocab, "accept", shown.term, relation)}>Accept<kbd>A</kbd></button>`}
        ${!isRejected && (!pick || pick.status) && html`<button class="btn" onClick=${() => decide(el, vocab, "reject", shown.term)}>${isAccepted ? "Reject instead" : "Reject"}<kbd>X</kbd></button>`}
        ${isRejected && html`<button class="btn" onClick=${() => decide(el, vocab, "reset", shown.term)}>Put back among the candidates</button>`}
        ${pick && html`<button class="btn" onClick=${() => setPick(null)}>Cancel</button>`}
        <span class="grow"></span>
        ${slot.state !== "no_match" ? html`<button class="btn quiet" onClick=${() => decide(el, vocab, "no_match")} title="Say that ${voc.name} has nothing for this, so it stops asking">No equivalent in ${voc.name}<kbd>N</kbd></button>`
          : html`<button class="btn quiet" onClick=${() => decide(el, vocab, "reset")}>Undo “no equivalent”<kbd>U</kbd></button>`}
      </div>
      ${(!pick || pick.status) && html`<section class="al-sec"><h3>${shown.origin === "human" ? "Where this comes from" : "Why the matcher proposed this"}</h3><${Why} term=${shown}/></section>`}`
    : html`<div class="empty" style="padding:8px 0 4px"><b>${slot.state === "no_match" ? `No equivalent in ${voc.name}` : `The matcher found nothing in ${voc.name}`}</b>
        ${slot.state === "no_match" ? `${slot.no_match.by || "Someone"} said this vocabulary has nothing for “${el.label}”. It will not be suggested again.` : `Not every concept has a standard counterpart: “${el.label}” may simply be yours. Search below if you know of a term, or say there is none.`}
        <div class="al-actions">${slot.state === "no_match" ? html`<button class="btn" onClick=${() => decide(el, vocab, "reset")}>Undo<kbd>U</kbd></button>`
          : html`<button class="btn" onClick=${() => decide(el, vocab, "no_match")}>No equivalent in ${voc.name}<kbd>N</kbd></button>`}</div></div>
      <${OurSide} el=${el} count=${count}/>`}
    ${others.length > 0 && html`<section class="al-sec"><h3>Other candidates</h3><div class="al-cands">${others.map(c => html`<button class="al-cand" key=${c.term} onClick=${() => setPick(c.term === (slot.accepted || slot.suggestion || {}).term ? null : c)}>
      <b><span style="font-weight:400;color:var(--ink-3)">${REL[c.relation].sym} </span>${c.label}${c.status === "accepted" ? " (accepted)" : ""}</b><span class="al-pct">${c.origin === "human" ? "by hand" : pct(c.confidence)}</span><small>${c.comment}</small></button>`)}</div></section>`}
    ${slot.rejected.length > 0 && html`<section class="al-sec"><h3>Rejected</h3><div class="al-cands">${slot.rejected.map(c => html`<button class="al-cand gone" key=${c.term} title="Look at it again" onClick=${() => setPick(c)}>
      <b>${c.label}</b><span class="al-pct">${c.decided_by || ""}</span></button>`)}</div></section>`}
    <section class="al-sec"><h3>Pick a term yourself</h3><${Finder} el=${el} vocab=${vocab} vocabName=${voc.name} onPick=${t => setPick({ ...t, term: t.id, relation: "closeMatch", confidence: null, origin: "human", signals: {}, why: [] })}/></section>
  </aside>`;
}

const FORMATS = [
  ["owl", "OWL ontology", "Turtle. Classes, properties, review status, mappings"],
  ["shacl", "SHACL shapes", "Turtle. The constraints instance data must meet"],
  ["sssom", "Mapping table", "SSSOM TSV, the format mapping tools exchange"],
  ["jsonld-context", "JSON-LD context", "Your terms, pointing at the standard IRIs"],
  ["instances", "Facts in standard terms", "Turtle. Every entity and fact, also typed with the mapped terms"],
  ["instances-jsonld", "Facts as JSON-LD", "The same graph for web and search tooling"],
];

function mark(text, fmt) {
  if (fmt !== "owl" && fmt !== "instances") return text;
  const out = [];
  for (const line of text.split("\n")) {
    const cls = /skos:\w+Match|owl:equivalent|rdfs:sub(Class|Property)Of (schema|fibo|cmns)|align:\w+ (?!a )/.test(line) ? "m" : /rev:(status|reviewed)/.test(line) ? "r" : /^@prefix/.test(line) ? "c"
      : fmt === "instances" && /\b(schema|fibo-[\w-]+|cmns-[\w-]+):\w/.test(line) ? "m" : "";
    out.push(cls ? html`<span class=${cls}>${line}</span>${"\n"}` : line + "\n");
  }
  return out;
}

function ExportDrawer({ onClose, accepted }) {
  const [fmt, setFmt] = useState("owl"), [all, setAll] = useState(false), [text, setText] = useState(null), [err, setErr] = useState("");
  const params = { format: fmt, mappings: all ? "all" : "accepted" };
  useEffect(() => { let live = true; setText(null); setErr("");
    fetch("/ui/align/export?" + new URLSearchParams({ ...params, preview: "1" }), { headers: { "x-ontosvc-actor": encodeURIComponent(reviewer()) } })
      .then(r => r.ok ? r.text() : Promise.reject(new Error(`The preview failed (${r.status})`))).then(t => live && setText(t), e => live && setErr(e.message));
    return () => { live = false; }; }, [fmt, all]);
  useEffect(() => { const k = e => e.key === "Escape" && onClose(); document.addEventListener("keydown", k); return () => document.removeEventListener("keydown", k); }, []);
  const lines = text ? text.split("\n").length : 0, big = text && text.length > 220000;
  const body = useMemo(() => text == null ? null : mark(big ? text.slice(0, 220000) : text, fmt), [text, fmt]);
  const usesMappings = fmt !== "shacl";
  return html`<div class="al-export"><div class="drawer-back" onClick=${onClose}></div>
    <aside class="drawer" role="dialog" aria-label="Export">
      <header><h2 class="grow">Export</h2><button class="btn primary" onClick=${() => download("/ui/align/export", params)}>Download</button>
        <button class="btn" onClick=${() => text && navigator.clipboard.writeText(text).then(() => toast("Copied"), () => toast("The browser refused to copy", true))}>Copy</button>
        <button class="btn quiet" onClick=${onClose} aria-label="Close">Close</button></header>
      <div class="body"><div class="cols">
        <div><div class="fmts" role="tablist" aria-label="Format">${FORMATS.map(([id, name, sub]) => html`<button role="tab" aria-selected=${id === fmt} onClick=${() => setFmt(id)}><b>${name}</b><small>${sub}</small></button>`)}</div>
          ${usesMappings && html`<label class="row small" style="margin:14px 9px 0;align-items:flex-start;flex-wrap:nowrap"><input type="checkbox" checked=${all} onChange=${e => setAll(e.target.checked)} style="margin-top:3px"/>
            <span>Include suggestions nobody decided yet<br/><span class="dim">Written as annotated axioms with their confidence, never as plain statements.</span></span></label>`}
          <p class="help" style="margin:14px 9px 0">${accepted ? `${plural(accepted, "accepted mapping")} ${accepted === 1 ? "is" : "are"} in this export.` : "No mapping is accepted yet, so the export has none. Accept a few first."}</p>
          ${(fmt === "owl" || fmt === "instances") && html`<div class="al-key" style="margin:12px 9px 0"><span><i style="background:var(--green-wash)"></i>mapping</span><span><i style="background:var(--blue-wash)"></i>review status</span></div>`}
        </div>
        <div style="min-width:0">${err ? html`<div class="empty err"><b>Could not build this export</b>${err}</div>` : text == null ? html`<div class="empty">Building the export</div>`
          : html`<pre tabindex="0" aria-label="Preview">${body}</pre><p class="help" style="margin-top:6px">${lines.toLocaleString()} lines${big ? ". The preview shows the beginning; the download has all of it." : ""}</p>`}</div>
      </div></div>
    </aside></div>`;
}

export function StandardsView({ id, query, graph }) {
  const state = useData(() => api("/ui/align"), []);
  const [text, setText] = useState(""), [pick, setPick] = useState(null), [rel, setRel] = useState(null), [exporting, setExporting] = useState(false), [busy, setBusy] = useState(false);
  const show = query.show || "all", kind = query.kind || "", only = query.only || "";
  const data = state.data;
  const nav = (elId, q) => go("standards", elId === undefined ? id : elId, { show: query.show, kind: query.kind, vocab: query.vocab, only: query.only, ...q });

  const rows = useMemo(() => {
    if (!data) return [];
    const classes = data.elements.filter(e => e.kind === "class"), kids = {};
    classes.forEach(c => { (kids[c.parent ? c.parent.id : ""] ||= []).push(c); });
    const tree = [], walk = (pid, d) => (kids[pid] || []).forEach(c => { tree.push({ ...c, depth: d }); walk(c.id, d + 1); });
    walk("", 0);
    classes.forEach(c => { if (!tree.some(t => t.id === c.id)) tree.push(c); });
    const props = data.elements.filter(e => e.kind === "property").sort((a, b) => ((a.domain || {}).label || "").localeCompare((b.domain || {}).label || "") || a.label.localeCompare(b.label));
    return [...tree, ...props];
  }, [data]);
  const vocabIds = data ? data.vocabularies.map(v => v.id) : [];
  const cols = only && vocabIds.includes(only) ? [only] : vocabIds;
  const visible = useMemo(() => { const t = text.trim().toLowerCase();
    return rows.filter(e => (!kind || e.kind === kind) && (show === "all" || cols.some(v => e.slots[v].state === show) || (show === "open" && cols.some(v => ["suggested", "weak"].includes(e.slots[v].state))))
      && (!t || e.label.toLowerCase().includes(t) || e.aliases.some(a => a.toLowerCase().includes(t)) || cols.some(v => { const s = e.slots[v].accepted || e.slots[v].suggestion; return s && s.label.toLowerCase().includes(t); }))); },
    [rows, show, kind, text, only, data]);
  const byId = useMemo(() => Object.fromEntries(rows.map(e => [e.id, e])), [rows]);
  const el = byId[id] || visible[0] || rows[0];
  const vocab = cols.includes(query.vocab) ? query.vocab : (el && cols.find(v => el.slots[v].state === "suggested")) || cols[0];
  useEffect(() => setPick(null), [el && el.id, vocab]);
  useEffect(() => setRel(null), [el && el.id, vocab, pick && pick.term]);

  const counts = useMemo(() => Object.fromEntries([...graph.classes.map(c => [c.id, c.instances]), ...graph.properties.map(p => [p.id, p.facts])]), [graph]);
  const open = data ? data.elements.reduce((n, e) => n + vocabIds.filter(v => e.slots[v].state === "suggested").length, 0) : 0;
  const accepted = data ? data.elements.reduce((n, e) => n + vocabIds.filter(v => e.slots[v].state === "accepted").length, 0) : 0;
  const sure = t => data ? data.elements.reduce((n, e) => n + vocabIds.filter(v => e.slots[v].state === "suggested" && e.slots[v].suggestion.confidence >= t).length, 0) : 0;

  // After a decision, move on to the next thing the matcher proposes, so a pass over the list is one key per item.
  const nextOpen = (fromId, fromVocab) => { const i = visible.findIndex(e => e.id === fromId);
    for (let k = 0; k <= visible.length; k++) { const e = visible[(i + k) % visible.length]; if (!e) break;
      for (const v of cols) { if (k === 0 && cols.indexOf(v) <= cols.indexOf(fromVocab)) continue; if (e.slots[v].state === "suggested") return [e.id, v]; } }
    return null; };
  const decide = (e, v, action, term = "", relation = "") => {
    const said = { accept: `Mapped ${e.label}`, reject: "Rejected. The next candidate moves up", no_match: `${e.label} has no equivalent there`, reset: term ? "Put back among the candidates" : "Undone" }[action];
    const had = e.slots[v].accepted;
    const advance = (action === "accept" && !(had && had.term === term)) || action === "no_match" ? nextOpen(e.id, v) : null;
    return act(() => api("/ui/align/decide", { method: "POST", body: { id: e.id, vocab: v, action, term, relation, reviewer: reviewer() } }), said)
      .then(r => { if (r) { setPick(null); if (advance) nav(advance[0], { vocab: advance[1] }); } });
  };
  const refresh = () => { setBusy(true); return act(() => api("/ui/align/refresh", { method: "POST", body: { reviewer: reviewer() } }), r => `Matched again: ${plural(r.suggestions, "candidate")}`).then(() => setBusy(false)); };
  const bulk = t => act(() => api("/ui/align/bulk", { method: "POST", body: { min_confidence: t, reviewer: reviewer() } }), r => `Accepted ${plural(r.accepted, "mapping")}`);

  const live = useRef({});
  live.current = { el, vocab, visible, cols, pick, rel };
  useEffect(() => { const k = e => { if (typing(e) || e.metaKey || e.ctrlKey || e.altKey || document.querySelector(".drawer, .modal")) return;
      const { el, vocab, visible, cols, pick, rel } = live.current; if (!el) return;
      const i = visible.findIndex(x => x.id === el.id), slot = el.slots[vocab], key = e.key.toLowerCase();
      const move = d => { const n = visible[Math.max(0, Math.min(visible.length - 1, i + d))]; if (n) { nav(n.id, { vocab }); requestAnimationFrame(() => { const r = document.querySelector(".al-row.on .el"); r && r.scrollIntoView({ block: "nearest" }); }); } };
      if (key === "j" || e.key === "ArrowDown") { e.preventDefault(); move(1); }
      else if (key === "k" || e.key === "ArrowUp") { e.preventDefault(); move(-1); }
      else if (e.key === "ArrowRight" || e.key === "ArrowLeft") { e.preventDefault(); const n = cols[(cols.indexOf(vocab) + (e.key === "ArrowRight" ? 1 : cols.length - 1)) % cols.length]; nav(el.id, { vocab: n }); }
      else if (key === "a") { const t = pick || (!slot.accepted && slot.suggestion); if (t) decide(el, vocab, "accept", t.term, rel || (pick ? pick.relation : "")); }
      else if (key === "x") { const t = slot.accepted || slot.suggestion; if (t && !pick) decide(el, vocab, "reject", t.term); }
      else if (key === "n") { if (slot.state !== "no_match") decide(el, vocab, "no_match"); }
      else if (key === "u") { if (slot.accepted || slot.state === "no_match") decide(el, vocab, "reset"); } };
    document.addEventListener("keydown", k); return () => document.removeEventListener("keydown", k); }, []);

  return html`<${Loading} state=${state}>${d => html`<div>
    <div class="al-head"><div class="grow"><h1>Standards</h1>
        <p class="lede">How your ontology lines up with ${d.vocabularies.map(v => v.name).join(" and ")}. The matcher proposes and you decide: only what a person accepted leaves in an export.</p></div>
      ${open > 0 && html`<${Menu} button=${(o, toggle) => html`<button class="btn" aria-haspopup="menu" aria-expanded=${o} onClick=${toggle}>Accept the confident ones</button>`}>
        ${[0.9, 0.8, 0.7].map(t => html`<button class="plain" role="menuitem" disabled=${!sure(t)} onClick=${() => sure(t) && bulk(t)}><b>${sure(t) ? `Accept ${plural(sure(t), "suggestion")}` : "Nothing"} at ${pct(t)} or more</b>
          <small>${t === 0.9 ? "The safest pass. Each one can be undone." : t === 0.8 ? "Expect about one in six to need a second look." : "Faster, and worth a skim afterwards."}</small></button>`)}<//>`}
      <button class="btn" disabled=${busy} onClick=${refresh} title="Run the matcher again on the current ontology. Decisions stay.">${busy ? "Matching" : "Match again"}</button>
      <button class="btn primary" onClick=${() => setExporting(true)}>Export</button></div>
    ${!d.state ? html`<div class="panel empty"><b>Nothing has been matched yet</b>Matching compares every class and property with ${d.vocabularies.map(v => `${(v.classes + v.properties).toLocaleString()} terms of ${v.name}`).join(" and ")}. It runs on this machine and takes a second or two.
        <div style="margin-top:10px"><button class="btn primary" disabled=${busy} onClick=${refresh}>${busy ? "Matching" : "Find matches"}</button></div></div>`
    : html`
      ${d.stale > 0 && html`<div class="al-banner"><span class="grow">${plural(d.stale, "class or property", "classes or properties")} appeared since the last match and ${d.stale === 1 ? "has" : "have"} no suggestions yet.</span><button class="btn sm" disabled=${busy} onClick=${refresh}>Match now</button></div>`}
      <${Coverage} data=${d} onFilter=${(s, v) => nav(null, { show: s, only: v, vocab: v })}/>
      <div class="al-main">
        <div class="al-list">
          <div class="al-tools">
            <div class="seg" role="group" aria-label="Show">${[["all", "All", d.elements.length], ["open", "To review", null], ["accepted", "Accepted", null], ["none", "Unmapped", null]].map(([s, l]) => html`<button aria-pressed=${show === s || (s === "open" && show === "suggested")} onClick=${() => nav(null, { show: s === "all" ? "" : s })}>${l}${s === "open" && open ? html`<span class="n">${open}</span>` : s === "accepted" && accepted ? html`<span class="n">${accepted}</span>` : null}</button>`)}</div>
            <select class="field" aria-label="Kind" value=${kind} onChange=${e => nav(null, { kind: e.target.value })}><option value="">Classes and properties</option><option value="class">Classes</option><option value="property">Properties</option></select>
            ${only && html`<button class="btn sm" onClick=${() => nav(undefined, { only: "" })}>Only ${(d.vocabularies.find(v => v.id === only) || {}).name} ×</button>`}
            <input class="field" value=${text} placeholder="Filter by name" aria-label="Filter by name" onInput=${e => setText(e.target.value)}/>
          </div>
          <div class="al-rows" style="--al-n:${cols.length}" role="table" aria-label="Mappings">
            <span class="h">Yours</span>${cols.map(v => html`<span class="h">${d.vocabularies.find(x => x.id === v).name}</span>`)}
            ${visible.length === 0 && html`<div class="empty" style="grid-column:1/-1"><b>Nothing to show here</b>${show === "open" || show === "suggested" ? "Every suggestion has been decided." : "No class or property fits these filters."}</div>`}
            ${visible.map((e, i) => html`${(i === 0 || visible[i - 1].kind !== e.kind) && html`<span class="sec">${e.kind === "class" ? "Classes" : "Properties"}</span>`}
              <div class="al-row ${el && e.id === el.id ? "on" : ""}" role="row" key=${e.id}>
                <button class="el" style=${e.kind === "class" && e.depth ? `padding-left:${10 + e.depth * 14}px` : null} onClick=${() => nav(e.id, { vocab: cols.includes(query.vocab) ? query.vocab : "" })}>
                  <b>${e.label}</b>${e.kind === "property" && html`<small>${e.domain ? e.domain.label : "?"} → ${e.range.label}</small>`}</button>
                ${cols.map(v => { const s = e.slots[v], t = s.suggestion;
                  return html`<div class="cell ${el && e.id === el.id && v === vocab ? "cur" : ""}" role="cell" onClick=${() => nav(e.id, { vocab: v })}>
                    <${Chip} slot=${s}/>${s.state === "suggested" && html`<span class="al-pct">${pct(t.confidence)}</span>`}
                    ${s.state === "suggested" && html`<span class="al-quick"><button class="y" aria-label="Accept ${t.label} for ${e.label}" title="Accept" onClick=${ev => { ev.stopPropagation(); decide(e, v, "accept", t.term); }}><${Check}/></button>
                      <button class="n" aria-label="Reject ${t.label} for ${e.label}" title="Reject" onClick=${ev => { ev.stopPropagation(); decide(e, v, "reject", t.term); }}><${Cross}/></button></span>`}</div>`; })}
              </div>`)}
          </div>
          <div class="al-foot"><span><kbd>J</kbd> <kbd>K</kbd> move</span><span><kbd>←</kbd> <kbd>→</kbd> vocabulary</span><span><kbd>A</kbd> accept</span><span><kbd>X</kbd> reject</span><span><kbd>N</kbd> no equivalent</span><span><kbd>U</kbd> undo</span>
            <span class="grow"></span><span title="Embedding model: ${d.state.embedder === "none" ? "none, names, definitions and structure only" : d.state.embedder}">Matched ${when(d.state.at)} on version ${d.state.ontology_version}</span></div>
        </div>
        ${el ? html`<${Detail} data=${d} el=${el} vocab=${vocab} setVocab=${v => nav(el.id, { vocab: v })} count=${counts[el.id]} byId=${byId} decide=${decide} pick=${pick} setPick=${setPick} rel=${rel} setRel=${setRel}/>` : html`<div class="empty">Pick a class or property.</div>`}
      </div>`}
    ${exporting && html`<${ExportDrawer} onClose=${() => setExporting(false)} accepted=${accepted}/>`}
  </div>`}<//>`;
}
