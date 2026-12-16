// Facts: one row component shared by every screen that shows a fact, its inline editor, and the fact explorer.
import { html, useState, useEffect, useRef, api, act, reviewer, useData, Loading, Pager, StatusFilter, StatusPicker, Status, Lock, Conf, Quote,
  EntityPicker, ClassSelect, Modal, href, go, plural, toast, factValue, STATUS_LABEL, af, openSource } from "./ui.js";

import { Marks, AssignMenu, SavedViews, ExportMenu } from "./team.js";

const STANCE = { asserted: "Stated as true", negated: "Stated as not true", hypothetical: "Being considered", requested: "Asked for" };
const REASONS = { wrong_value: "The value is wrong", wrong_entity: "It is about a different thing", not_stated: "The source does not say this", outdated: "No longer true", other: "Another reason" };

export const Triple = ({ f, link = true }) => html`<span class="triple">
  ${f.subject ? html`<a class="name" href=${link ? href("entities", f.subject.id) : null}>${f.subject.name}</a>` : html`<span class="faint">unknown</span>`}
  <a class="p" href=${href("ontology", f.property.id)} title="Open this property">${f.property.label}</a>
  ${f.object ? html`<a class="name" href=${href("entities", f.object.id)}>${f.object.name}</a>` : html`<span class="v">${String(f.value ?? "")}</span>`}
  ${f.assertion_status !== "asserted" && html`<span class="tag ${f.assertion_status}" title=${STANCE[f.assertion_status]}>${f.assertion_status}</span>`}
</span>`;

export function FactEditor({ f, properties, onDone }) {
  const [pid, setPid] = useState(f.property.id);
  const prop = properties.find(p => p.id === pid) || f.property;
  const [obj, setObj] = useState(f.object);
  const [value, setValue] = useState(f.object ? "" : String(f.value ?? ""));
  const [stance, setStance] = useState(f.assertion_status);
  const [reason, setReason] = useState("wrong_value");
  const [busy, setBusy] = useState(false);
  const save = async () => {
    const edit = {};
    if (pid !== f.property.id) edit.property_id = pid;
    if (prop.kind === "object") { if (obj && (!f.object || obj.id !== f.object.id || edit.property_id)) edit.object_id = obj.id; }
    else if (value !== String(f.value ?? "") || edit.property_id) edit.value = value;
    if (stance !== f.assertion_status) edit.assertion_status = stance;
    if (!Object.keys(edit).length) return onDone();
    if (prop.kind === "object" && !obj) return toast("Choose the entity this fact points to", true);
    setBusy(true);
    const r = await act(() => api(`/ui/facts/${f.id}/edit`, { method: "POST", body: { edit, reason, reviewer: reviewer() } }), "Saved the corrected fact. The old version is kept as rejected.");
    setBusy(false);
    if (r) onDone();
  };
  return html`<div class="editor" onClick=${e => e.stopPropagation()}>
    <div class="cols">
      <label>Property<select class="field" value=${pid} onChange=${e => { setPid(e.target.value); setObj(null); }}>
        ${properties.filter(p => p.status === "accepted").map(p => html`<option value=${p.id}>${p.label} (${p.domain_label || ""})</option>`)}</select></label>
      ${prop.kind === "object"
        ? html`<label>Points to<${EntityPicker} value=${obj} classId=${prop.range} onPick=${setObj}/></label>`
        : html`<label>Value<input class="field" ref=${af} value=${value} onInput=${e => setValue(e.target.value)}/></label>`}
      <label>How the source says it<select class="field" value=${stance} onChange=${e => setStance(e.target.value)}>
        ${Object.entries(STANCE).map(([k, v]) => html`<option value=${k}>${v}</option>`)}</select></label>
      <label>What was wrong<select class="field" value=${reason} onChange=${e => setReason(e.target.value)}>
        ${Object.entries(REASONS).map(([k, v]) => html`<option value=${k}>${v}</option>`)}</select></label>
    </div>
    <div class="row"><button class="btn primary" disabled=${busy} onClick=${save}>Save correction</button><button class="btn quiet" onClick=${onDone}>Cancel</button>
      <span class="help">Later runs learn from this: the same wording will not be read the old way again.</span></div>
  </div>`;
}

// Everything about one fact: the statement, its status, why the agents believed it, and the fixes.
export function FactBody({ f, properties, quotes = 2, showTriple = true, editing, setEditing }) {
  const [own, setOwn] = useState(false);
  const isEditing = editing ?? own, setEd = setEditing || setOwn;
  const gone = f.state !== "committed" && f.state !== "pending";
  return html`<div class="fact ${gone ? "gone" : ""}">
    ${showTriple && html`<${Triple} f=${f}/>`}
    <div class="fact-meta">
      <${StatusPicker} kind="fact" id=${f.id} status=${f.review}/>
      <${Lock} on=${f.locked}/>
      ${f.origin === "agent" && html`<${Conf} value=${f.confidence}/>`}
      ${f.flagged && !gone && f.review === "UNREVIEWED" && html`<span class="tag flag" title="The agents were not sure about this one">needs a look</span>`}
      ${f.state === "superseded" && html`<span class="tag" title="A newer value replaced this one">replaced${f.valid_to ? " on " + f.valid_to : ""}</span>`}
      ${f.state === "pending" && html`<span class="tag flag">held back</span>`}
      ${(f.valid_from || f.valid_to) && !gone && html`<span class="faint small" title="When this was true in the world">${f.valid_from ? "since " + f.valid_from.slice(0, 10) : ""}${f.valid_to ? " until " + f.valid_to.slice(0, 10) : ""}</span>`}
      ${f.state === "merged" && html`<span class="tag" title="The same fact was stated more than once; its sources were moved to the fact that was kept">merged into another fact</span>`}
      ${f.state === "retracted" && html`<span class="tag" title="Its only source was deleted, or its property was retired">withdrawn</span>`}
      ${!gone && !isEditing && html`<button class="btn sm quiet" onClick=${e => { e.stopPropagation(); setEd(true); }}>Edit</button>`}
      <${Marks} kind="fact" id=${f.id} label=${`${f.subject ? f.subject.name : "?"}, ${f.property.label}, ${factValue(f)}`}/>
    </div>
    ${(f.evidence || []).slice(0, quotes).map(ev => html`<${Quote} ev=${ev} factId=${f.id}/>`)}
    ${f.evidence_count > quotes && html`<div class="faint small" style="margin-top:3px">and ${plural(f.evidence_count - quotes, "more source")} saying the same</div>`}
    ${!f.evidence_count && f.origin === "human" && html`<div class="faint small" style="margin-top:3px">Entered by a person, no source quote.</div>`}
    ${isEditing && html`<${FactEditor} f=${f} properties=${properties} onDone=${() => setEd(false)}/>`}
  </div>`;
}

export async function bulkTag(kind, ids, review) {
  const r = await act(() => api("/review/tags/bulk", { method: "POST", body: { items: ids.map(id => ({ kind, id, review, reviewer: reviewer() })) } }),
    r => r.failed.length ? `${r.tagged} marked ${STATUS_LABEL[review].toLowerCase()}, ${r.failed.length} could not be changed: ${r.failed[0].error}` : `Marked ${plural(r.tagged, kind)} ${STATUS_LABEL[review].toLowerCase()}`);
  return r;
}

export function BulkBar({ kind, ids, clear, children }) {
  if (!ids.length) return null;
  const tag = s => bulkTag(kind, ids, s).then(r => r && clear());
  return html`<div class="bulk" role="region" aria-label="Actions for the selection">
    <b class="num">${ids.length} selected</b>
    <button class="btn" onClick=${() => tag("ACCEPTED")}>Accept</button>
    <button class="btn" onClick=${() => tag("REVIEWED")}>Mark reviewed</button>
    <button class="btn" onClick=${() => tag("REJECTED")}>Reject</button>
    <button class="btn" onClick=${() => tag("UNREVIEWED")}>Mark unreviewed</button>
    <${AssignMenu} kind=${kind} ids=${ids} onDone=${clear}/>
    ${children}
    <button class="btn quiet" style="color:inherit" onClick=${clear}>Clear</button>
  </div>`;
}

export function AddFact({ subject, properties, onClose }) {
  const mine = properties.filter(p => p.status === "accepted");
  const [pid, setPid] = useState(mine[0] && mine[0].id);
  const prop = mine.find(p => p.id === pid);
  const [obj, setObj] = useState(null);
  const [value, setValue] = useState("");
  const [stance, setStance] = useState("asserted");
  const save = async () => {
    const r = await act(() => api("/ui/facts", { method: "POST", body: { subject_id: subject.id, property_id: pid, object_id: obj && obj.id, value: value || null, assertion_status: stance, reviewer: reviewer() } }), "Added the fact");
    if (r) onClose();
  };
  if (!prop) return html`<${Modal} title="Add a fact" onClose=${onClose}><p>The class of “${subject.name}” has no properties yet. Add one in the ontology first.</p><div class="row"><button class="btn" onClick=${onClose}>Close</button></div><//>`;
  return html`<${Modal} title=${`Add a fact about ${subject.name}`} onClose=${onClose}>
    <div class="editor" style="margin:0"><div class="cols">
      <label>Property<select class="field" value=${pid} onChange=${e => { setPid(e.target.value); setObj(null); }}>${mine.map(p => html`<option value=${p.id}>${p.label}</option>`)}</select></label>
      ${prop.kind === "object" ? html`<label>Points to (${prop.range_label})<${EntityPicker} value=${obj} classId=${prop.range} onPick=${setObj}/></label>`
        : html`<label>Value (${prop.range})<input class="field" value=${value} onInput=${e => setValue(e.target.value)}/></label>`}
      <label>Kind of statement<select class="field" value=${stance} onChange=${e => setStance(e.target.value)}>${Object.entries(STANCE).map(([k, v]) => html`<option value=${k}>${v}</option>`)}</select></label>
    </div></div>
    <div class="row"><button class="btn primary" onClick=${save}>Add fact</button><button class="btn quiet" onClick=${onClose}>Cancel</button></div><//>`;
}

const CONF = { "": "Any confidence", low: "Under 0.75", mid: "0.75 to 0.9", high: "Over 0.9" };
const CONF_RANGE = { low: [null, 0.7499], mid: [0.75, 0.9], high: [0.9001, null] };

export function FactsView({ query, graph }) {
  const q = { q: "", review: "", property_id: "", class_id: "", conf: "", flagged: "", state: "live", sort: "recent", offset: 0, ...query };
  const set = patch => go("facts", null, { ...q, offset: 0, ...patch });
  const limit = 40;
  const [lo, hi] = CONF_RANGE[q.conf] || [null, null];
  const state = useData(() => api("/ui/facts", { params: { ...q, conf: null, flagged: q.flagged || null, min_conf: lo, max_conf: hi, limit } }), [JSON.stringify(q)]);
  const [sel, setSel] = useState(new Set());
  const [cur, setCur] = useState(0);
  const [editing, setEditing] = useState(null);
  const [text, setText] = useState(q.q);
  useEffect(() => setText(q.q), [q.q]);
  useEffect(() => { setSel(new Set()); setCur(0); }, [JSON.stringify(q)]);
  const rows = state.data ? state.data.items : [];
  const refs = useRef({});
  const toggle = id => setSel(s => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });
  useEffect(() => {
    const k = e => {
      if (e.target.closest("input, textarea, select") || e.metaKey || e.ctrlKey || e.altKey || !rows.length) return;
      const f = rows[cur];
      const tag = s => f && act(() => api("/review/tags", { method: "POST", body: { kind: "fact", id: f.id, review: s, reviewer: reviewer() } }), `Marked ${STATUS_LABEL[s].toLowerCase()}`);
      const move = d => { const n = Math.max(0, Math.min(rows.length - 1, cur + d)); setCur(n); refs.current[n] && refs.current[n].scrollIntoView({ block: "nearest" }); };
      if (e.key === "j" || e.key === "ArrowDown") { e.preventDefault(); move(1); }
      else if (e.key === "k" || e.key === "ArrowUp") { e.preventDefault(); move(-1); }
      else if (e.key === "a") tag("ACCEPTED"); else if (e.key === "x") tag("REJECTED"); else if (e.key === "u") tag("UNREVIEWED");
      else if (e.key === "e" && f) { e.preventDefault(); setEditing(f.id); }
      else if (e.key === " " && f) { e.preventDefault(); toggle(f.id); }
      else if (e.key === "Enter" && f && f.evidence[0]) { const ev = f.evidence[0]; openSource(ev.doc_id, [ev.start, ev.end], f.id); }
    };
    document.addEventListener("keydown", k); return () => document.removeEventListener("keydown", k);
  }, [rows, cur]);
  const props = graph.properties;
  return html`<div>
    <div class="page-head"><div><h1>Facts</h1><p class="lede">Every statement the agents extracted, with the words it came from. All of it is usable now; correct what is wrong when you see it.</p></div>
      <span class="grow"></span><${SavedViews} view="facts" query=${q}/><${ExportMenu} what="facts" params=${{ ...q, conf: null, offset: null, min_conf: lo, max_conf: hi }}/></div>
    <div class="toolbar">
      <form onSubmit=${e => { e.preventDefault(); set({ q: text }); }}><input class="field" style="width:230px" placeholder="Filter by name or value" value=${text} onInput=${e => setText(e.target.value)} onBlur=${() => text !== q.q && set({ q: text })}/></form>
      <select class="field" value=${q.property_id} onChange=${e => set({ property_id: e.target.value })} aria-label="Property"><option value="">Any property</option>
        ${props.filter(p => p.status === "accepted").map(p => html`<option value=${p.id}>${p.label} (${p.facts})</option>`)}</select>
      <${ClassSelect} classes=${graph.classes} value=${q.class_id} onChange=${v => set({ class_id: v })}/>
      <select class="field" value=${q.conf} onChange=${e => set({ conf: e.target.value })} aria-label="Confidence">${Object.entries(CONF).map(([k, v]) => html`<option value=${k}>${v}</option>`)}</select>
      <select class="field" value=${q.state} onChange=${e => set({ state: e.target.value })} aria-label="Which facts"><option value="live">Current facts</option><option value="all">Include replaced and rejected</option><option value="superseded">Replaced only</option></select>
      <label class="row" style="gap:5px"><input type="checkbox" checked=${q.flagged === "true"} onChange=${e => set({ flagged: e.target.checked ? "true" : "" })}/>Needs a look</label>
    </div>
    <div class="toolbar">
      <${StatusFilter} value=${q.review} counts=${state.data ? state.data.facets.review : {}} onChange=${v => set({ review: v })}/>
      <span class="grow"></span>
      <span class="help"><kbd>j</kbd> <kbd>k</kbd> move, <kbd>a</kbd> accept, <kbd>x</kbd> reject, <kbd>e</kbd> edit, <kbd>space</kbd> select, <kbd>enter</kbd> read source</span>
    </div>
    <div class="panel"><${Loading} state=${state}>${d => d.items.length ? html`<table class="list">
      <thead><tr><th class="check"><input type="checkbox" aria-label="Select all on this page" checked=${rows.length && rows.every(f => sel.has(f.id))}
          onChange=${e => setSel(e.target.checked ? new Set(rows.map(f => f.id)) : new Set())}/></th>
        <th><button aria-sort=${q.sort === "subject" ? "ascending" : null} onClick=${() => set({ sort: "subject" })}>Fact</button></th>
        <th style="width:44%">Where it comes from</th>
        <th><button aria-sort=${q.sort.includes("confidence") ? "other" : null} onClick=${() => set({ sort: q.sort === "confidence" ? "-confidence" : "confidence" })}>Confidence ${q.sort === "confidence" ? "↑" : q.sort === "-confidence" ? "↓" : ""}</button></th>
        <th>Status</th></tr></thead>
      <tbody>${d.items.map((f, i) => { const gone = f.state !== "committed" && f.state !== "pending"; return html`<tr key=${f.id} ref=${el => refs.current[i] = el}
          class="${sel.has(f.id) ? "sel" : ""} ${i === cur ? "cur" : ""} ${gone ? "gone" : ""}" onClick=${() => setCur(i)}>
        <td class="check"><input type="checkbox" aria-label="Select this fact" checked=${sel.has(f.id)} onChange=${() => toggle(f.id)}/></td>
        <td><${Triple} f=${f}/>
          <div class="fact-meta">
            ${f.subject && html`<span class="tag class">${f.subject.class}</span>`}
            ${f.flagged && !gone && f.review === "UNREVIEWED" && html`<span class="tag flag">needs a look</span>`}
            ${f.state === "superseded" && html`<span class="tag">replaced</span>`}
            <${Lock} on=${f.locked}/>
            <${Marks} kind="fact" id=${f.id} label=${`${f.subject ? f.subject.name : "?"}, ${f.property.label}, ${factValue(f)}`}/>
            ${!gone && editing !== f.id && html`<button class="btn sm quiet" onClick=${() => setEditing(f.id)}>Edit</button>`}
          </div>
          ${editing === f.id && html`<${FactEditor} f=${f} properties=${props} onDone=${() => setEditing(null)}/>`}</td>
        <td>${f.evidence.slice(0, 1).map(ev => html`<${Quote} ev=${ev} factId=${f.id}/>`)}
          ${f.evidence_count > 1 && html`<span class="faint small">and ${plural(f.evidence_count - 1, "more source")}</span>`}
          ${!f.evidence_count && html`<span class="faint small">Entered by a person</span>`}</td>
        <td>${f.origin === "agent" ? html`<${Conf} value=${f.confidence}/>` : html`<span class="faint small">by hand</span>`}</td>
        <td><${StatusPicker} kind="fact" id=${f.id} status=${f.review}/></td></tr>`; })}</tbody></table>`
      : html`<div class="empty"><b>No facts match these filters</b>Clear a filter, or run the agents from the overview to extract more.</div>`}<//></div>
    ${state.data && html`<${Pager} total=${state.data.total} offset=${+q.offset} limit=${limit} noun="fact" onChange=${o => go("facts", null, { ...q, offset: o })}/>`}
    <${BulkBar} kind="fact" ids=${[...sel]} clear=${() => setSel(new Set())}/>
  </div>`;
}
