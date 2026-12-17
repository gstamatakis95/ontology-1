// The ontology: an outline of the class hierarchy, a map of classes and the relations between them,
// and an inspector where a class or property is read and edited in place.
import { html, useState, useEffect, useRef, useMemo, api, act, reviewer, useData, Loading, StatusPicker, Status, Glyph, Lock, Conf, Quote, Menu,
  ClassSelect, Modal, Editable, Aliases, href, go, plural, when, toast, af } from "./ui.js";
import { Marks, OwnerControl, Discussion } from "./team.js";
import { WatchButton } from "./alerts.js";
import { Triple } from "./facts.js";

const DATATYPES = ["string", "number", "integer", "date", "money", "enum", "boolean"];
const ops = (list, done, rationale = "") => act(() => api("/ontology/ops", { method: "POST", body: { ops: list, reviewer: reviewer(), rationale } })
  .then(r => { if (r.failed && r.failed.length) throw new Error(r.failed[0].error.replace(/^\w+: /, "")); return r; }), done);

// ---- layout: a small deterministic force simulation -------------------------------------------
const nodeW = c => Math.max(70, c.label.length * 7.7 + 42 + (c.instances ? String(c.instances).length * 7 + 8 : 0));
function layout(classes, edges) {
  const N = classes.length;
  if (!N) return {};
  const idx = Object.fromEntries(classes.map((c, i) => [c.id, i]));
  const pos = classes.map((c, i) => { const a = (i / N) * Math.PI * 2; return { x: Math.cos(a) * 260, y: Math.sin(a) * 200, w: nodeW(c) }; });
  const links = edges.filter(e => e.a in idx && e.b in idx && e.a !== e.b).map(e => ({ a: idx[e.a], b: idx[e.b], isa: e.isa }));
  const K = 88;
  for (let it = 0; it < 420; it++) {
    const t = 26 * (1 - it / 420) + 0.6;
    const d = pos.map(() => ({ x: 0, y: 0 }));
    for (let i = 0; i < N; i++) for (let j = i + 1; j < N; j++) {
      const dx = (pos[i].x - pos[j].x) / 1.35, dy = pos[i].y - pos[j].y;   // labels are wide: ask for more room sideways
      const dist = Math.max(14, Math.hypot(dx, dy));
      const f = (K * K) / dist / dist;
      d[i].x += dx * f * 1.35; d[i].y += dy * f; d[j].x -= dx * f * 1.35; d[j].y -= dy * f;
    }
    for (const l of links) {
      const dx = pos[l.a].x - pos[l.b].x, dy = pos[l.a].y - pos[l.b].y;
      const dist = Math.max(1, Math.hypot(dx, dy));
      const f = (dist / K) * (l.isa ? 1.5 : 0.45) / 1;
      d[l.a].x -= dx * f * 0.5; d[l.a].y -= dy * f * 0.5; d[l.b].x += dx * f * 0.5; d[l.b].y += dy * f * 0.5;
    }
    for (let i = 0; i < N; i++) {
      d[i].x -= pos[i].x * 0.9; d[i].y -= pos[i].y * 1.2;
      const m = Math.hypot(d[i].x, d[i].y) || 1;
      pos[i].x += (d[i].x / m) * Math.min(m, t); pos[i].y += (d[i].y / m) * Math.min(m, t);
    }
  }
  for (let pass = 0; pass < 60; pass++) {          // remove any remaining label overlap
    let moved = false;
    for (let i = 0; i < N; i++) for (let j = i + 1; j < N; j++) {
      const ox = (pos[i].w + pos[j].w) / 2 + 26 - Math.abs(pos[i].x - pos[j].x), oy = 58 - Math.abs(pos[i].y - pos[j].y);
      if (ox > 0 && oy > 0) { const s = pos[i].y <= pos[j].y ? -1 : 1; pos[i].y += s * oy / 2; pos[j].y -= s * oy / 2; moved = true; }
    }
    if (!moved) break;
  }
  // labels are wide and short, so a layout that is roomy sideways can be stretched downwards for free
  const xs = pos.map(p => p.x), ys = pos.map(p => p.y);
  const w = Math.max(...xs) - Math.min(...xs) + 160, h = Math.max(...ys) - Math.min(...ys) + 60;
  const sy = Math.max(1, Math.min(1.7, (w * 0.82) / h));
  return Object.fromEntries(classes.map((c, i) => [c.id, { x: pos[i].x, y: pos[i].y * sy }]));
}

function edgePath(a, b, bend, wa, wb) {
  if (a === b) { const x = a.x + wa / 2 - 14, y = a.y - 15; return { d: `M${x - 16} ${y}c-8 -46 44 -46 32 0`, lx: x + 2, ly: y - 40 }; }
  // clip the line at both label boxes
  const clip = (p, q, w) => { const dx = q.x - p.x, dy = q.y - p.y; const s = Math.min((w / 2 + 3) / (Math.abs(dx) || 1e-6), 19 / (Math.abs(dy) || 1e-6), 0.49); return { x: p.x + dx * s, y: p.y + dy * s }; };
  const s = clip(a, b, wa), e = clip(b, a, wb);
  const mx = (s.x + e.x) / 2, my = (s.y + e.y) / 2, dx = e.x - s.x, dy = e.y - s.y, len = Math.hypot(dx, dy) || 1;
  const cx = mx - (dy / len) * bend, cy = my + (dx / len) * bend;
  return { d: `M${s.x} ${s.y}Q${cx} ${cy} ${e.x} ${e.y}`, lx: (mx + cx) / 2, ly: (my + cy) / 2 };
}

function OntologyMap({ g, selected, onSelect, showNames }) {
  const live = useMemo(() => g.classes.filter(c => c.status === "accepted"), [g]);
  const rel = useMemo(() => g.properties.filter(p => p.status === "accepted" && p.kind === "object"), [g]);
  const structure = live.map(c => c.id + (c.parent || "")).join() + rel.map(p => p.id + p.domain + p.range).join();
  const base = useMemo(() => layout(live, [...live.filter(c => c.parent).map(c => ({ a: c.id, b: c.parent, isa: true })), ...rel.map(p => ({ a: p.domain, b: p.range }))]), [structure]);
  const [moved, setMoved] = useState({});
  const pos = { ...base, ...moved };
  const box = useMemo(() => {
    const xs = Object.values(base).map(p => p.x), ys = Object.values(base).map(p => p.y);
    if (!xs.length) return { x: -300, y: -200, w: 600, h: 400 };
    const x0 = Math.min(...xs) - 90, x1 = Math.max(...xs) + 90, y0 = Math.min(...ys) - 70, y1 = Math.max(...ys) + 50;
    return { x: x0, y: y0, w: x1 - x0, h: y1 - y0 };
  }, [structure]);
  const [view, setView] = useState(box);
  useEffect(() => setView(box), [box]);
  const svg = useRef(), drag = useRef(null);
  const pt = e => { const r = svg.current.getBoundingClientRect(); const s = Math.max(view.w / r.width, view.h / r.height);
    return { x: view.x + view.w / 2 + (e.clientX - r.left - r.width / 2) * s, y: view.y + view.h / 2 + (e.clientY - r.top - r.height / 2) * s, s }; };
  const down = (e, id) => { e.stopPropagation(); const p = pt(e); drag.current = id ? { id, dx: pos[id].x - p.x, dy: pos[id].y - p.y, moved: false } : { pan: true, x: e.clientX, y: e.clientY, v: view, s: p.s }; svg.current.setPointerCapture(e.pointerId); };
  const move = e => { const d = drag.current; if (!d) return;
    if (d.pan) setView({ ...d.v, x: d.v.x - (e.clientX - d.x) * d.s, y: d.v.y - (e.clientY - d.y) * d.s });
    else { const p = pt(e); d.moved = true; setMoved(m => ({ ...m, [d.id]: { x: p.x + d.dx, y: p.y + d.dy } })); } };
  const up = () => { const d = drag.current; drag.current = null; if (d && d.id && !d.moved) onSelect(d.id); };
  const zoom = f => setView(v => { const w = Math.min(4000, Math.max(240, v.w * f)), h = v.h * (w / v.w); return { x: v.x + (v.w - w) / 2, y: v.y + (v.h - h) / 2, w, h }; });
  useEffect(() => { const el = svg.current; const wh = e => { e.preventDefault(); zoom(e.deltaY > 0 ? 1.12 : 0.89); }; el.addEventListener("wheel", wh, { passive: false }); return () => el.removeEventListener("wheel", wh); }, []);
  const byId = Object.fromEntries(live.map(c => [c.id, c]));
  const selClass = byId[selected] ? selected : null;
  const selProp = rel.find(p => p.id === selected);
  const near = new Set();
  if (selClass) { near.add(selClass); live.forEach(c => { if (c.parent === selClass) near.add(c.id); }); if (byId[selClass].parent) near.add(byId[selClass].parent);
    rel.forEach(p => { if (p.domain === selClass) near.add(p.range); if (p.range === selClass) near.add(p.domain); }); }
  if (selProp) { near.add(selProp.domain); near.add(selProp.range); }
  const focus = near.size > 0;
  const pairCount = {};
  const edges = rel.filter(p => pos[p.domain] && pos[p.range]).map(p => {
    const key = [p.domain, p.range].sort().join("|"); const n = (pairCount[key] = (pairCount[key] || 0) + 1);
    const sign = p.domain < p.range ? 1 : -1;
    const bend = sign * (18 + (n - 1) * 26) * (n % 2 ? 1 : -1) * (n > 1 ? 1 : 1);
    const hot = selProp ? p.id === selProp.id : selClass ? (p.domain === selClass || p.range === selClass) : false;
    return { p, hot, ...edgePath(pos[p.domain], pos[p.range], bend, nodeW(byId[p.domain]), nodeW(byId[p.range])) };
  });
  return html`<svg ref=${svg} viewBox="${view.x} ${view.y} ${view.w} ${view.h}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Map of classes and their relations"
      onPointerDown=${e => down(e, null)} onPointerMove=${move} onPointerUp=${up} onDblClick=${() => setView(box)}>
    <defs>
      <marker id="arr" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 1L10 5L0 9z" fill="var(--ink-2)"/></marker>
      <marker id="arr-hot" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0 1L10 5L0 9z" fill="var(--blue)"/></marker>
      <marker id="isa" viewBox="0 0 12 12" refX="11" refY="6" markerWidth="11" markerHeight="11" orient="auto-start-reverse"><path d="M1 1L11 6L1 11z" fill="var(--paper)" stroke="var(--ink)" stroke-width="1.4"/></marker>
    </defs>
    ${live.filter(c => c.parent && pos[c.parent]).map(c => { const e = edgePath(pos[c.id], pos[c.parent], 0, nodeW(c), nodeW(byId[c.parent]));
      return html`<g class="gedge isa ${focus && !(near.has(c.id) && near.has(c.parent) && (c.id === selClass || c.parent === selClass)) ? "dim" : ""}"><path d=${e.d} marker-end="url(#isa)"/></g>`; })}
    ${edges.map(e => html`<g class="gedge ${e.hot ? "hot" : focus ? "dim" : ""}" onPointerDown=${ev => ev.stopPropagation()} onClick=${() => onSelect(e.p.id)}>
      <path d=${e.d} marker-end=${e.hot ? "url(#arr-hot)" : "url(#arr)"}/>
      ${(showNames || e.hot) && html`<text x=${e.lx} y=${e.ly + 4} text-anchor="middle">${e.p.label}</text>`}</g>`)}
    ${live.map(c => { const p = pos[c.id], w = nodeW(c); return html`<g class="gnode ${c.id === selClass ? "sel" : ""} ${focus && !near.has(c.id) ? "dim" : ""}" transform="translate(${p.x - w / 2} ${p.y - 17})"
        tabindex="0" role="button" aria-label="${c.label}, ${c.review.toLowerCase()}, ${c.instances} entities" onPointerDown=${e => down(e, c.id)} onKeyDown=${e => e.key === "Enter" && onSelect(c.id)}>
      <rect width=${w} height="34" rx="4"/>
      <g class="st ${c.review}" transform="translate(9 10.5)"><${Glyph} status=${c.review}/></g>
      <text x="28" y="21.5">${c.label}</text>
      <text class="cnt" x=${w - 8} y="21.5" text-anchor="end">${c.instances || ""}</text></g>`; })}
  </svg>`;
}

function Outline({ g, selected, onSelect, showRetired }) {
  const kids = {};
  g.classes.filter(c => showRetired || c.status === "accepted").forEach(c => (kids[(c.status === "accepted" && c.parent) || ""] ||= []).push(c));
  const branch = p => (kids[p] || []).sort((a, b) => (a.status !== "accepted") - (b.status !== "accepted") || a.label.localeCompare(b.label)).map(c => html`<li>
    <button class="node" aria-current=${c.id === selected} onClick=${() => onSelect(c.id)}>
      <${Status} status=${c.review} label=${false}/><span class=${c.status === "accepted" ? "" : "retired"}>${c.label}</span><${Lock} on=${c.locked}/><span class="n">${c.instances || ""}</span></button>
    ${kids[c.id] && html`<ul>${branch(c.id)}</ul>`}</li>`);
  return html`<ul>${branch("")}</ul>`;
}

function AddClass({ g, parent, onClose }) {
  const [label, setLabel] = useState(""), [definition, setDef] = useState(""), [par, setPar] = useState(parent || "");
  const save = async () => { if (!label.trim()) return; const r = await ops([{ op: "add_class", label: label.trim(), definition, parent: par || null, aliases: [] }], `Added class “${label.trim()}”`);
    if (r) { onClose(); const c = r.changeset_id && (await api("/ui/graph")).classes.find(c => c.label === label.trim()); if (c) go("ontology", c.id); } };
  return html`<${Modal} title="Add a class" onClose=${onClose}>
    <div class="editor" style="margin:0"><label>Name<input class="field" ref=${af} value=${label} onInput=${e => setLabel(e.target.value)} onKeyDown=${e => e.key === "Enter" && save()}/></label>
      <label>What it means<textarea class="field" value=${definition} onInput=${e => setDef(e.target.value)}></textarea></label>
      <label>Kind of<${ClassSelect} classes=${g.classes} value=${par} onChange=${setPar} any="Nothing (top level)"/></label></div>
    <p class="help">Classes you add are locked: agents can file entities under them but cannot rename or remove them.</p>
    <div class="row"><button class="btn primary" onClick=${save}>Add class</button><button class="btn quiet" onClick=${onClose}>Cancel</button></div><//>`;
}

function AddProperty({ g, domain, onClose }) {
  const [label, setLabel] = useState(""), [kind, setKind] = useState("object"), [dom, setDom] = useState(domain), [range, setRange] = useState(""), [card, setCard] = useState("many"), [definition, setDef] = useState("");
  const save = async () => { if (!label.trim() || !range) return toast("Give the property a name and say what it points to", true);
    const r = await ops([{ op: "add_property", kind, label: label.trim(), domain: dom, range, cardinality: card, definition }], `Added property “${label.trim()}”`); if (r) onClose(); };
  return html`<${Modal} title="Add a property" onClose=${onClose}>
    <div class="editor" style="margin:0"><div class="cols">
      <label>Name<input class="field" ref=${af} value=${label} placeholder="for example: renews on" onInput=${e => setLabel(e.target.value)}/></label>
      <label>Belongs to<${ClassSelect} classes=${g.classes} value=${dom} onChange=${setDom} any=${null}/></label>
      <label>Holds<select class="field" value=${kind} onChange=${e => { setKind(e.target.value); setRange(""); }}><option value="object">A link to another entity</option><option value="data">A plain value</option></select></label>
      ${kind === "object" ? html`<label>Points to<${ClassSelect} classes=${g.classes} value=${range} onChange=${setRange} any="Choose a class"/></label>`
        : html`<label>Type of value<select class="field" value=${range} onChange=${e => setRange(e.target.value)}><option value="">Choose a type</option>${DATATYPES.map(d => html`<option>${d}</option>`)}</select></label>`}
      <label>How many<select class="field" value=${card} onChange=${e => setCard(e.target.value)}><option value="many">Many values at once</option><option value="one">One value at a time</option></select></label></div>
      <label>What it means<textarea class="field" value=${definition} onInput=${e => setDef(e.target.value)}></textarea></label></div>
    <div class="row"><button class="btn primary" onClick=${save}>Add property</button><button class="btn quiet" onClick=${onClose}>Cancel</button></div><//>`;
}

function MergeInto({ g, el, isClass, onClose }) {
  const pool = (isClass ? g.classes : g.properties.filter(p => p.kind === el.kind)).filter(x => x.status === "accepted" && x.id !== el.id);
  const [target, setTarget] = useState("");
  const t = pool.find(x => x.id === target);
  const save = async () => { const r = await ops([{ op: "merge", source: el.id, target }], `Merged “${el.label}” into “${t.label}”`); if (r) { onClose(); go("ontology", target); } };
  return html`<${Modal} title=${`Merge “${el.label}” into another ${isClass ? "class" : "property"}`} onClose=${onClose}>
    <p>Everything filed under “${el.label}” moves to the one you choose, and “${el.label}” stays on as another name for it.</p>
    ${isClass ? html`<${ClassSelect} classes=${pool} value=${target} onChange=${setTarget} any="Choose the class to keep"/>`
      : html`<select class="field" value=${target} onChange=${e => setTarget(e.target.value)}><option value="">Choose the property to keep</option>${pool.map(p => html`<option value=${p.id}>${p.label} (${p.domain_label})</option>`)}</select>`}
    <div class="row"><button class="btn primary" disabled=${!target} onClick=${save}>Merge</button><button class="btn quiet" onClick=${onClose}>Cancel</button></div><//>`;
}

function Inspector({ g, id, readonly }) {
  const state = useData(() => api(`/ui/elements/${id}`), [id]);
  const [dialog, setDialog] = useState(null);
  if (readonly) { const el = [...g.classes, ...g.properties].find(x => x.id === id);
    return el ? html`<div><div class="insp-title"><h2>${el.label}</h2></div><p class="def" style="margin-top:8px">${el.definition}</p>
      <p class="help" style="margin-top:12px">This is how it looked in version ${g.version}. Switch to the latest version to edit.</p></div>` : html`<div class="empty">This did not exist in version ${g.version}.</div>`; }
  return html`<${Loading} state=${state}>${d => { const el = d.element, isClass = d.kind === "class", kind = d.kind, retired = el.status !== "accepted";
    return html`<div>
      ${isClass ? html`<div class="crumbs">${d.ancestors.map(a => html`<a href=${href("ontology", a.id)}>${a.label}</a><i>›</i>`)}<span>class</span></div>`
        : html`<div class="crumbs"><a href=${href("ontology", el.domain)}>${d.domain_label}</a><i>›</i><span>property</span></div>`}
      <div class="insp-title"><h2 style="flex:1">${retired ? html`<s>${el.label}</s>` : html`<${Editable} value=${el.label} onSave=${v => ops([{ op: "rename", target: id, label: v }], `Renamed to “${v}”. The old name still works as an alias.`)}/>`}</h2><${Lock} on=${el.locked}/></div>
      <div class="row" style="margin-top:6px"><${StatusPicker} kind=${kind} id=${id} status=${el.review}/>
        ${d.element.proposal && el.origin === "agent" && html`<${Conf} value=${d.element.proposal.confidence}/>`}
        <span class="faint small">${el.origin === "agent" ? "Proposed by the agents" : "Added by a person"}</span></div>
      ${!retired && html`<section style="margin-top:12px"><dl class="kv"><dt>Owner</dt><dd><${OwnerControl} id=${id}/></dd></dl></section>`}
      ${retired && html`<p class="help" style="margin-top:8px">Retired${el.merged_into ? html`, merged into <a class="link" href=${href("ontology", el.merged_into)}>${(([...g.classes, ...g.properties].find(x => x.id === el.merged_into)) || {}).label}</a>` : ""}. It is kept for the record and will not be proposed again.</p>`}
      <section><h3>Meaning</h3><div class="def">${retired ? el.definition : html`<${Editable} value=${el.definition} multiline placeholder="Say what this means in one sentence" onSave=${v => ops([{ op: "set_definition", target: id, definition: v }], "Saved the definition")}/>`}</div></section>
      ${!retired && html`<section><h3>Also called</h3><${Aliases} list=${el.aliases} onAdd=${a => ops([{ op: "add_alias", target: id, alias: a }], `Added “${a}”`)} onRemove=${a => ops([{ op: "remove_alias", target: id, alias: a }], `Removed “${a}”`)}/></section>`}
      ${isClass && !retired && html`<section><dl class="kv"><dt>Kind of</dt><dd><${ClassSelect} classes=${g.classes.filter(c => c.id !== id)} value=${el.parent || ""} any="Nothing (top level)"
          onChange=${v => ops([{ op: "set_parent", target: id, parent: v || null }], "Moved")}/></dd>
        ${d.children.length > 0 && html`<dt>Kinds</dt><dd class="row" style="gap:5px">${d.children.map(c => html`<a class="tag class" href=${href("ontology", c.id)}>${c.label}</a>`)}</dd>`}</dl></section>`}
      ${!isClass && !retired && html`<section><dl class="kv">
        <dt>Belongs to</dt><dd><${ClassSelect} classes=${g.classes} value=${el.domain} any=${null} onChange=${v => ops([{ op: "set_domain_range", target: id, domain: v }], "Changed what it belongs to")}/></dd>
        <dt>${el.kind === "object" ? "Points to" : "Holds"}</dt><dd>${el.kind === "object" ? html`<${ClassSelect} classes=${g.classes} value=${el.range} any=${null} onChange=${v => ops([{ op: "set_domain_range", target: id, range: v }], "Changed what it points to")}/>`
          : html`<select class="field" value=${el.range} onChange=${e => ops([{ op: "set_domain_range", target: id, range: e.target.value }], "Changed the type of value")}>${DATATYPES.map(t => html`<option>${t}</option>`)}</select>`}</dd>
        <dt>How many</dt><dd><div class="seg"><button aria-pressed=${el.cardinality === "one"} onClick=${() => el.cardinality !== "one" && ops([{ op: "set_cardinality", target: id, cardinality: "one" }], "Now holds one value at a time")}>One at a time</button>
          <button aria-pressed=${el.cardinality === "many"} onClick=${() => el.cardinality !== "many" && ops([{ op: "set_cardinality", target: id, cardinality: "many" }], "Now holds many values")}>Many</button></div></dd></dl></section>`}
      ${isClass && html`<section><div class="row"><h3 class="grow" style="margin:0">Properties</h3>${!retired && html`<button class="btn sm" onClick=${() => setDialog("prop")}>Add property</button>`}</div>
        ${d.properties.length ? html`<div class="plist">${d.properties.map(p => html`<button onClick=${() => go("ontology", p.id)}>
          <span><${Status} status=${p.review} label=${false}/> <b>${p.label}</b> <${Lock} on=${p.locked}/></span><span class="dim small">${p.cardinality === "one" ? "one" : "many"}</span>
          <small>${p.incoming ? `from ${p.domain_label}` : `to ${p.range_label}`}${p.inherited ? `, inherited from ${p.domain_label}` : ""}</small></button>`)}</div>`
          : html`<p class="help">No properties yet. Add one, or run discovery again after ingesting more sources.</p>`}</section>
      <section><div class="row"><h3 class="grow" style="margin:0">${plural(d.instance_count, "entity", "entities")}</h3>${d.instance_count > 0 && html`<a class="link small" href=${href("entities", null, { class_id: id })}>See all</a>`}</div>
        <div class="row" style="gap:5px;margin-top:6px">${d.instances.map(e => html`<a class="tag class" href=${href("entities", e.id)}>${e.name}</a>`)}</div></section>`}
      ${!isClass && html`<section><div class="row"><h3 class="grow" style="margin:0">${plural(d.fact_count, "fact")}</h3>${d.fact_count > 0 && html`<a class="link small" href=${href("facts", null, { property_id: id })}>See all</a>`}</div>
        <div class="stack" style="margin-top:6px;gap:6px">${d.facts.slice(0, 5).map(f => html`<div><${Triple} f=${f}/></div>`)}</div></section>`}
      ${d.evidence.length > 0 && html`<section><h3>Why the agents proposed it</h3>${d.element.proposal && html`<p class="help">Seen ${plural(d.element.proposal.support || 0, "time")} in the sources. For example:</p>`}
        ${d.evidence.slice(0, 3).map(ev => html`<${Quote} ev=${ev}/>`)}</section>`}
      ${!retired && html`<section class="row">
        <${WatchButton} kind=${kind} id=${id} label=${isClass ? `every ${el.label}` : el.label} sm=${true}/>
        ${isClass && html`<button class="btn sm" onClick=${() => setDialog("sub")}>Add a kind of ${el.label}</button>`}
        <button class="btn sm" onClick=${() => setDialog("merge")}>Merge into another</button>
        ${el.locked ? html`<button class="btn sm" onClick=${() => ops([{ op: "unlock", target: id }], "Unlocked. Agents may change it again.")}>Unlock</button>`
          : html`<button class="btn sm" onClick=${() => ops([{ op: "lock", target: id }], "Locked against agent changes")}>Lock</button>`}
        <a class="btn sm" href=${href("proposals", "new", { target: id })}>Propose a change</a>
        <button class="btn sm danger" onClick=${() => confirm(`Retire “${el.label}”? It stays in the history and the agents will not propose it again.`) && ops([{ op: "deprecate", target: id }], `Retired “${el.label}”`)}>Retire</button></section>`}
      <section><h3>Discussion</h3><${Discussion} kind=${kind} id=${id} key=${id}/></section>
      <section><h3>History</h3><div class="feed">${d.history.map(h => html`<div><time>${when(h.at)}</time><span><span class=${h.author_kind === "human" ? "human-dot" : "agent-dot"}></span>${h.text} <span class="faint">by ${h.author}, v${h.version}</span></span></div>`)}</div></section>
      ${dialog === "prop" && html`<${AddProperty} g=${g} domain=${id} onClose=${() => setDialog(null)}/>`}
      ${dialog === "sub" && html`<${AddClass} g=${g} parent=${id} onClose=${() => setDialog(null)}/>`}
      ${dialog === "merge" && html`<${MergeInto} g=${g} el=${el} isClass=${isClass} onClose=${() => setDialog(null)}/>`}
    </div>`; }}<//>`;
}

export function OntologyView({ id, query, graph }) {
  const version = query.version || "";
  const old = useData(() => version ? api("/ui/graph", { params: { version } }) : Promise.resolve(null), [version]);
  const versions = useData(() => api("/ui/versions"), []);
  const g = version ? old.data : graph;
  const [names, setNames] = useState(null);
  const [retired, setRetired] = useState(false);
  const [adding, setAdding] = useState(false);
  if (!g) return html`<div class="empty">Loading</div>`;
  const live = g.classes.filter(c => c.status === "accepted"), rels = g.properties.filter(p => p.status === "accepted" && p.kind === "object");
  const showNames = names ?? rels.length <= 26;
  const select = x => go("ontology", x, version ? { version } : null);
  const nRetired = g.classes.filter(c => c.status !== "accepted").length;
  return html`<div>
    <div class="page-head"><div><h1>Ontology</h1><p class="lede">${plural(live.length, "class", "classes")} and ${plural(g.properties.filter(p => p.status === "accepted").length, "property", "properties")}. Select anything to read it, rename it, move it or merge it. Your edits apply at once and the agents work around them.</p></div>
      <span class="grow"></span>
      <label class="row small dim">Version<select class="field" value=${version} onChange=${e => go("ontology", id, e.target.value ? { version: e.target.value } : null)}>
        <option value="">${graph.version} (latest)</option>${(versions.data || []).filter(v => v.version !== graph.version).map(v => html`<option value=${v.version}>${v.version}</option>`)}</select></label>
      <${Menu} button=${(o, t) => html`<button class="btn" aria-expanded=${o} onClick=${t}>Export</button>`}>
        ${[["owl", "OWL (Turtle)"], ["shacl", "SHACL shapes"], ["linkml", "LinkML"], ["jsonschema", "JSON Schema"], ["json", "JSON"]].map(([f, l]) => html`<button class="plain" onClick=${() => window.open(`/ontology/export?format=${f}${version ? "&version=" + version : ""}`)}>${l}</button>`)}<//>
      ${!version && html`<button class="btn primary" onClick=${() => setAdding(true)}>Add class</button>`}
    </div>
    ${version && html`<p class="panel" style="padding:8px 12px;margin-bottom:10px">You are looking at version ${version}. Editing is off here. <a class="link" href=${href("ontology", id)}>Go to the latest version</a></p>`}
    ${live.length === 0 ? html`<div class="panel empty"><b>The ontology is empty</b>Ingest some transcripts or pages, then run discovery from the overview. Or add the first class yourself.</div>` : html`<div class="onto">
      <div class="outline"><${Outline} g=${g} selected=${id} onSelect=${select} showRetired=${retired}/>
        ${nRetired > 0 && html`<label class="row small dim" style="padding:10px 6px"><input type="checkbox" checked=${retired} onChange=${e => setRetired(e.target.checked)}/>Show ${nRetired} retired</label>`}</div>
      <div class="map"><${OntologyMap} g=${g} selected=${id} onSelect=${select} showNames=${showNames}/>
        <div class="tools"><label class="btn sm"><input type="checkbox" checked=${showNames} onChange=${e => setNames(e.target.checked)}/>Relation names</label>
          <span class="help" style="align-self:center">Drag to move, scroll to zoom, double-click to reset</span></div>
        <div class="key"><span><svg width="30" height="10"><path d="M1 5H20" stroke="var(--ink)" stroke-width="1.6"/><path d="M20 1L29 5L20 9z" fill="var(--paper)" stroke="var(--ink)" stroke-width="1.2"/></svg>is a kind of</span>
          <span><svg width="30" height="10"><path d="M1 5H24" stroke="var(--ink-2)"/><path d="M23 2L29 5L23 8z" fill="var(--ink-2)"/></svg>relation</span>
          <span class="st UNREVIEWED"><${Glyph} status="UNREVIEWED"/>unreviewed</span><span class="st REVIEWED"><${Glyph} status="REVIEWED"/>reviewed</span><span class="st ACCEPTED"><${Glyph} status="ACCEPTED"/>accepted</span></div></div>
      <div class="inspector">${id ? html`<${Inspector} g=${g} id=${id} readonly=${!!version} key=${id + version}/>`
        : html`<div class="empty" style="padding:8px 0"><b>Nothing selected</b>Pick a class in the outline or on the map. Arrows with a hollow head mean “is a kind of”; the others are relations between classes.</div>`}</div>
    </div>`}
    ${adding && html`<${AddClass} g=${g} onClose=${() => setAdding(false)}/>`}
  </div>`;
}
