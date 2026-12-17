// Entities: the list with filters and bulk fixes, and the page for one entity.
import { html, useState, useEffect, api, act, reviewer, useData, Loading, Pager, StatusFilter, StatusPicker, Lock, Quote, EntityPicker, ClassSelect, Modal,
  Editable, Aliases, href, go, plural, when, toast, af } from "./ui.js";
import { FactBody, BulkBar, AddFact } from "./facts.js";
import { EntityTimeline } from "./temporal.js";
import { Marks, SavedViews, ExportMenu, Discussion, AssignControl, useTeam } from "./team.js";
import { SummaryPanel, AgentActions } from "./knowledge.js";
import { WatchButton, EntityAlerts } from "./alerts.js";

function MergeDialog({ rows, onClose, onDone }) {
  const [keep, setKeep] = useState(rows.slice().sort((a, b) => b.facts - a.facts)[0].id);
  const save = async () => { const k = rows.find(r => r.id === keep);
    const r = await act(() => api("/ui/entities/merge", { method: "POST", body: { target: keep, sources: rows.filter(r => r.id !== keep).map(r => r.id), reviewer: reviewer() } }),
      `Merged ${plural(rows.length - 1, "entity", "entities")} into “${k.name}”`); if (r) onDone(keep); };
  return html`<${Modal} title="Merge these into one entity" onClose=${onClose}>
    <p>They are the same real-world thing. Choose the name to keep. The others become its aliases, and their facts and mentions move over.</p>
    <div class="stack" style="gap:4px">${rows.map(r => html`<label class="row"><input type="radio" name="keep" checked=${keep === r.id} onChange=${() => setKeep(r.id)}/><b>${r.name}</b>
      <span class="dim small">${r.class}${r.facts != null ? ", " + plural(r.facts, "fact") : ""}</span></label>`)}</div>
    <p class="help">From now on the agents file every one of these names under the entity you keep.</p>
    <div class="row"><button class="btn primary" onClick=${save}>Merge</button><button class="btn quiet" onClick=${onClose}>Cancel</button></div><//>`;
}

function RetypeDialog({ ids, graph, onClose, onDone }) {
  const [cls, setCls] = useState("");
  const save = async () => { const r = await act(() => api("/ui/entities/retype", { method: "POST", body: { ids, class_id: cls, reviewer: reviewer() } }), `Changed the class of ${plural(ids.length, "entity", "entities")}`); if (r) onDone(); };
  return html`<${Modal} title=${`Change the class of ${plural(ids.length, "entity", "entities")}`} onClose=${onClose}>
    <${ClassSelect} classes=${graph.classes} value=${cls} onChange=${setCls} any="Choose a class"/>
    <p class="help">Facts that no longer fit the new class are flagged for a look, not deleted.</p>
    <div class="row"><button class="btn primary" disabled=${!cls} onClick=${save}>Change class</button><button class="btn quiet" onClick=${onClose}>Cancel</button></div><//>`;
}

function AddEntity({ graph, classId, onClose }) {
  const [name, setName] = useState(""), [cls, setCls] = useState(classId || "");
  const save = async () => { const r = await act(() => api("/ui/entities", { method: "POST", body: { name, class_id: cls, reviewer: reviewer() } }), `Added “${name}”`); if (r) { onClose(); go("entities", r.id); } };
  return html`<${Modal} title="Add an entity" onClose=${onClose}>
    <div class="editor" style="margin:0"><label>Name<input class="field" ref=${af} value=${name} onInput=${e => setName(e.target.value)}/></label>
      <label>Class<${ClassSelect} classes=${graph.classes} value=${cls} onChange=${setCls} any="Choose a class"/></label></div>
    <div class="row"><button class="btn primary" disabled=${!name.trim() || !cls} onClick=${save}>Add entity</button><button class="btn quiet" onClick=${onClose}>Cancel</button></div><//>`;
}

export function EntitiesView({ query, graph }) {
  const q = { q: "", review: "", class_id: "", sort: "name", offset: 0, ...query };
  const set = patch => go("entities", null, { ...q, offset: 0, ...patch });
  const limit = 50;
  const state = useData(() => api("/ui/entities", { params: { ...q, limit } }), [JSON.stringify(q)]);
  const [sel, setSel] = useState(new Map());
  const [dialog, setDialog] = useState(null);
  const [text, setText] = useState(q.q);
  useEffect(() => setText(q.q), [q.q]);
  useEffect(() => setSel(new Map()), [q.q, q.review, q.class_id]);
  const toggle = e => setSel(s => { const n = new Map(s); n.has(e.id) ? n.delete(e.id) : n.set(e.id, e); return n; });
  const rows = state.data ? state.data.items : [];
  const th = (key, label, cls = "") => html`<th class=${cls}><button aria-sort=${q.sort === key ? "ascending" : null} onClick=${() => set({ sort: key })}>${label}</button></th>`;
  return html`<div>
    <div class="page-head"><div><h1>Entities</h1><p class="lede">The people, accounts, products and other things the agents found. Merge duplicates, fix a class or a name, and mark what you have checked.</p></div>
      <span class="grow"></span><${SavedViews} view="entities" query=${q}/><${ExportMenu} what="entities" params=${{ ...q, offset: null }}/><button class="btn" onClick=${() => setDialog("add")}>Add entity</button></div>
    <div class="toolbar">
      <form onSubmit=${e => { e.preventDefault(); set({ q: text }); }}><input class="field" style="width:230px" placeholder="Filter by name or alias" value=${text} onInput=${e => setText(e.target.value)} onBlur=${() => text !== q.q && set({ q: text })}/></form>
      <${ClassSelect} classes=${graph.classes} value=${q.class_id} onChange=${v => set({ class_id: v })}/>
      <${StatusFilter} value=${q.review} counts=${state.data ? state.data.facets.review : {}} onChange=${v => set({ review: v })}/>
    </div>
    <div class="panel"><${Loading} state=${state}>${d => d.items.length ? html`<table class="list">
      <thead><tr><th class="check"><input type="checkbox" aria-label="Select all on this page" checked=${rows.length && rows.every(e => sel.has(e.id))}
        onChange=${ev => setSel(ev.target.checked ? new Map(rows.map(e => [e.id, e])) : new Map())}/></th>
        ${th("name", "Name")}${th("class", "Class")}<th>Also called</th>${th("facts", "Facts", "r")}${th("documents", "Sources", "r")}<th>Status</th></tr></thead>
      <tbody>${d.items.map(e => html`<tr key=${e.id} class="${sel.has(e.id) ? "sel" : ""} ${e.status === "rejected" ? "gone" : ""}">
        <td class="check"><input type="checkbox" aria-label="Select ${e.name}" checked=${sel.has(e.id)} onChange=${() => toggle(e)}/></td>
        <td><a class="name" href=${href("entities", e.id)}>${e.name}</a> <${Lock} on=${e.locked}/> <${Marks} kind="entity" id=${e.id} label=${e.name}/></td>
        <td><a class="tag class" href=${href("ontology", e.class_id)}>${e.class}</a></td>
        <td class="dim">${e.aliases.slice(0, 3).join(", ")}${e.aliases.length > 3 ? ` and ${e.aliases.length - 3} more` : ""}</td>
        <td class="r num">${e.facts}</td><td class="r num">${e.documents}</td>
        <td><${StatusPicker} kind="entity" id=${e.id} status=${e.review}/></td></tr>`)}</tbody></table>`
      : html`<div class="empty"><b>No entities match these filters</b>Clear a filter, or add the entity yourself.</div>`}<//></div>
    ${state.data && html`<${Pager} total=${state.data.total} offset=${+q.offset} limit=${limit} noun="entity" onChange=${o => go("entities", null, { ...q, offset: o })}/>`}
    <${BulkBar} kind="entity" ids=${[...sel.keys()]} clear=${() => setSel(new Map())}>
      <button class="btn" onClick=${() => setDialog("retype")}>Change class</button>
      <button class="btn" disabled=${sel.size < 2} title=${sel.size < 2 ? "Select two or more to merge" : ""} onClick=${() => setDialog("merge")}>Merge</button><//>
    ${dialog === "merge" && html`<${MergeDialog} rows=${[...sel.values()]} onClose=${() => setDialog(null)} onDone=${() => { setDialog(null); setSel(new Map()); }}/>`}
    ${dialog === "retype" && html`<${RetypeDialog} ids=${[...sel.keys()]} graph=${graph} onClose=${() => setDialog(null)} onDone=${() => { setDialog(null); setSel(new Map()); }}/>`}
    ${dialog === "add" && html`<${AddEntity} graph=${graph} classId=${q.class_id} onClose=${() => setDialog(null)}/>`}
  </div>`;
}

// The entity in the middle, what it is linked to around it.
function Ego({ e }) {
  const links = [];
  const seen = new Set();
  for (const f of e.facts) {
    if (!f.object || !f.subject || (f.state !== "committed" && f.state !== "pending")) continue;
    const out = f.subject.id === e.id, other = out ? f.object : f.subject;
    if (other.id === e.id || seen.has(other.id + f.property.id)) continue;
    seen.add(other.id + f.property.id);
    links.push({ other, label: f.property.label, out, negated: f.assertion_status === "negated" });
  }
  const show = links.slice(0, 10);
  if (!show.length) return null;
  const W = 340, H = 290, cx = W / 2, cy = H / 2, rx = 84, ry = 108;
  return html`<svg class="ego" viewBox="0 0 ${W} ${H}" role="img" aria-label="Entities linked to ${e.name}">
    ${show.map((l, i) => { const a = -Math.PI / 2 + (i / show.length) * Math.PI * 2, x = cx + Math.cos(a) * rx, y = cy + Math.sin(a) * ry;
      const anchor = Math.abs(Math.cos(a)) < 0.3 ? "middle" : Math.cos(a) > 0 ? "start" : "end";
      return html`<g><line x1=${cx} y1=${cy} x2=${x} y2=${y} stroke-dasharray=${l.negated ? "3 3" : null}/>
        <text class="lbl" x=${cx + (x - cx) * 0.6} y=${cy + (y - cy) * 0.6 + 3} text-anchor="middle">${l.label.length > 14 ? l.label.slice(0, 13) + "…" : l.label}</text>
        <a href=${href("entities", l.other.id)}><circle cx=${x} cy=${y} r="4" fill="var(--sheet)" stroke="var(--ink)" stroke-width="1.3"/>
          <text x=${x + (anchor === "start" ? 8 : anchor === "end" ? -8 : 0)} y=${y + (anchor === "middle" ? (Math.sin(a) > 0 ? 17 : -9) : 4)} text-anchor=${anchor}>${l.other.name.length > 13 ? l.other.name.slice(0, 12) + "…" : l.other.name}</text></a></g>`; })}
    <circle cx=${cx} cy=${cy} r="7" fill="var(--ink)"/>
  </svg>`;
}

export function EntityView({ id, graph }) {
  const state = useData(() => api(`/ui/entities/${id}`), [id]);
  const [dialog, setDialog] = useState(null);
  const [mergeWith, setMergeWith] = useState(null);
  const [showGone, setShowGone] = useState(false);
  return html`<${Loading} state=${state}>${e => {
    if (e.id !== id) { go("entities", e.id); return null; }   // followed a merge redirect
    const patch = (body, done) => act(() => api(`/ui/entities/${e.id}`, { method: "PATCH", body: { ...body, reviewer: reviewer() } }), done);
    const live = e.facts.filter(f => f.state === "committed" || f.state === "pending"), gone = e.facts.length - live.length;
    const groups = new Map();
    for (const f of showGone ? e.facts : live) {
      const out = f.subject && f.subject.id === e.id;
      const key = f.property.id + (out ? ">" : "<");
      if (!groups.has(key)) groups.set(key, { label: f.property.label, out, id: f.property.id, facts: [] });
      groups.get(key).facts.push(f);
    }
    const line = new Set(e.class_path.map(c => c.id));
    const props = graph.properties.filter(p => line.has(p.domain));
    return html`<div>
      <div class="crumbs" style="margin-bottom:6px"><a href=${href("entities")}>Entities</a><i>›</i>${e.class_path.map(c => html`<a href=${href("ontology", c.id)}>${c.label}</a><i>›</i>`)}</div>
      <div class="page-head" style="align-items:flex-start">
        <div style="min-width:0"><h1><${Editable} value=${e.name} onSave=${v => patch({ name: v }, `Renamed to “${v}”. The old name still resolves here.`)}/> <${Lock} on=${e.locked}/></h1>
          <div class="row" style="margin-top:8px"><${StatusPicker} kind="entity" id=${e.id} status=${e.review}/>
            <${ClassSelect} classes=${graph.classes} value=${e.class_id} any=${null} cls="field" onChange=${v => act(() => api("/ui/entities/retype", { method: "POST", body: { ids: [e.id], class_id: v, reviewer: reviewer() } }), "Changed the class")}/>
            <span class="faint small">${e.origin === "agent" ? "Found by the agents" : "Added by a person"}${e.reviewed_by ? `, last reviewed by ${e.reviewed_by} ${when(e.reviewed_at)}` : ""}</span></div>
          <div style="margin-top:10px"><${Aliases} list=${e.aliases} onAdd=${a => patch({ aliases: [...e.aliases, a] }, `“${a}” now resolves to this entity`)} onRemove=${a => patch({ aliases: e.aliases.filter(x => x !== a) }, `Removed “${a}”`)}/></div></div>
        <span class="grow"></span>
        <${WatchButton} kind="entity" id=${e.id} label=${e.name}/>
        <a class="btn" href=${href("graph", null, { focus: e.id })}>Show in graph</a>
        <button class="btn" onClick=${() => setDialog("fact")}>Add fact</button>
        <button class="btn" onClick=${() => setDialog("merge")}>Merge with another</button>
      </div>
      ${e.status === "rejected" && html`<p class="panel" style="padding:8px 12px;margin-bottom:12px">This entity was rejected. It is kept for the record and left out of exports. Change its status to bring it back.</p>`}
      <${EntityAlerts} entityId=${e.id}/>
      <${SummaryPanel} entityId=${e.id}/>
      <${EntityTimeline} entityId=${e.id}/>
      <div class="two">
        <div>
          ${groups.size === 0 && html`<div class="empty" style="padding-left:0"><b>No facts yet</b>Nothing has been extracted about this entity. Add a fact, or wait for the next run.</div>`}
          ${[...groups.values()].sort((a, b) => b.out - a.out || a.label.localeCompare(b.label)).map(g => html`<div class="group">
            <h3><a href=${href("ontology", g.id)}>${g.label}</a><small>${g.out ? "" : "pointing here"}</small></h3>
            <div>${g.facts.map(f => html`<${FactBody} key=${f.id} f=${f} properties=${graph.properties}/>`)}</div></div>`)}
          ${gone > 0 && html`<p style="margin-top:12px"><button class="link" onClick=${() => setShowGone(!showGone)}>${showGone ? "Hide" : "Show"} ${plural(gone, "replaced or rejected fact")}</button></p>`}
        </div>
        <div class="side">
          <section><h3>Assigned to</h3><${AssignControl} kind="entity" id=${e.id}/></section>
          <section><h3>Discussion</h3><${Discussion} kind="entity" id=${e.id} key=${e.id}/></section>
          <section><${Ego} e=${e}/></section>
          ${e.possible_duplicates.length > 0 && html`<section><h3>Could be the same as</h3>
            ${e.possible_duplicates.map(d => html`<div class="row" style="padding:5px 0;border-bottom:1px solid var(--line-2)"><a class="name grow" href=${href("entities", d.id)}>${d.name}</a><span class="dim small">${d.class}</span>
              <button class="btn sm" onClick=${() => setMergeWith(d)}>Merge</button>
              <button class="btn sm quiet" onClick=${() => act(() => api("/ui/entities/not-duplicate", { method: "POST", body: { a: e.id, b: d.id, reviewer: reviewer() } }), "Noted. The agents will keep these two apart.")}>Different</button></div>`)}</section>`}
          <section><h3>Mentioned in ${plural(e.documents.length, "source")}</h3>
            ${e.documents.slice(0, 12).map(d => html`<a class="row" style="padding:5px 0;border-bottom:1px solid var(--line-2)" href=${href("sources", d.id, { entity: e.id })}>
              <span class="grow name" style="font-weight:500">${d.title}</span><span class="dim small num">${d.mentions}×</span></a>`)}
            ${e.documents.length > 12 && html`<p class="help" style="margin-top:6px">and ${e.documents.length - 12} more</p>`}</section>
          <${AgentActions} entityId=${e.id}/>
          ${e.merged_from.length > 0 && html`<section><h3>Merged in</h3><p class="dim">${e.merged_from.map(m => m.name).join(", ")}</p></section>`}
          <section><h3>History</h3><div class="feed">${e.history.slice(0, 12).map(h => html`<div><time>${when(h.at)}</time><span><span class=${h.author_kind === "human" ? "human-dot" : "agent-dot"}></span>${h.text} <span class="faint">by ${h.author}</span></span></div>`)}</div></section>
        </div>
      </div>
      ${dialog === "fact" && html`<${AddFact} subject=${e} properties=${props} onClose=${() => setDialog(null)}/>`}
      ${dialog === "merge" && html`<${Modal} title=${`Merge “${e.name}” with another entity`} onClose=${() => setDialog(null)}>
        <p>Find the entity that is the same real-world thing.</p><${EntityPicker} autofocus onPick=${o => { if (o.id !== e.id) { setDialog(null); setMergeWith(o); } }}/>
        <div class="row"><button class="btn quiet" onClick=${() => setDialog(null)}>Cancel</button></div><//>`}
      ${mergeWith && html`<${MergeDialog} rows=${[{ id: e.id, name: e.name, class: e.class, facts: live.length }, { ...mergeWith, facts: mergeWith.facts }]} onClose=${() => setMergeWith(null)}
        onDone=${keep => { setMergeWith(null); go("entities", keep); }}/>`}
    </div>`; }}<//>`;
}
