// History: every version of the ontology with what changed, and the running log of who did what.
import { html, useState, api, act, reviewer, useData, Loading, href, go, plural, when } from "./ui.js";
import { DiffLines } from "./proposals.js";
import { Person } from "./team.js";

const FIELD = { label: "name", definition: "definition", parent: "parent class", aliases: "other names", domain: "belongs to", range: "points to", cardinality: "how many values",
  status: "status", locked: "lock", disjoint_with: "mutually exclusive with", key: "identifying property", merged_into: "merged into", enum_values: "allowed values", examples: "examples", origin: "author" };

function show(v, names) {
  if (v == null || v === "") return "nothing";
  if (Array.isArray(v)) return v.length ? v.map(x => names[x] || x).join(", ") : "none";
  if (typeof v === "boolean") return v ? "on" : "off";
  return names[v] || String(v);
}

function Diff({ v, graph }) {
  const state = useData(() => api("/ontology/diff", { params: { from: v.previous, to: v.version } }), [v.version]);
  const names = Object.fromEntries([...graph.classes, ...graph.properties].map(x => [x.id, x.label]));
  const kind = x => ("domain" in x ? "property" : "class");
  const isProp = new Set(graph.properties.map(p => p.id));
  return html`<${Loading} state=${state}>${d => { d.added.forEach(x => names[x.id] = x.label);
    const quiet = f => !["origin", "examples"].includes(f);
    return html`<div class="diff">
      ${d.added.map(x => html`<div class="add"><b>+</b><span><a class="name" href=${href("ontology", x.id)}>${x.label}</a> <span class="dim">new ${kind(x)}${x.parent ? `, a kind of ${names[x.parent] || x.parent}` : ""}${"domain" in x ? `, from ${names[x.domain] || x.domain} to ${names[x.range] || x.range}` : ""}</span></span></div>`)}
      ${d.changed.map(x => html`<div class="chg"><b>~</b><span><a class="name" href=${href("ontology", x.id)}>${x.label}</a>
        ${Object.entries(x.fields).filter(([f]) => quiet(f)).map(([f, c]) => html`<div class="small">${FIELD[f] || f}: <s>${show(c.from, names)}</s> to <ins>${show(c.to, names)}</ins></div>`)}</span></div>`)}
      ${d.removed.map(x => html`<div class="del"><b>−</b><span><a class="name" href=${href("ontology", x.id)}>${x.label}</a> <span class="dim">${isProp.has(x.id) ? "property" : "class"} retired${x.fields.merged_into && x.fields.merged_into.to ? `, merged into ${names[x.fields.merged_into.to] || ""}` : ""}</span></span></div>`)}
      ${!d.added.length && !d.changed.length && !d.removed.length && html`<p class="help">Nothing differs between these two versions.</p>`}
    </div>`; }}<//>`;
}

function Versions({ id, graph }) {
  const state = useData(() => api("/ui/versions"), []);
  const revert = (v, force) => act(() => api(`/changesets/${v.changeset_id}/revert`, { method: "POST", params: { reviewer: reviewer(), force: force || null } }).then(r => {
    if (!r.reverted) { if (confirm(`${plural(r.conflicts.length, "later change")} built on this one. Undo it anyway? The later changes to the same classes and properties are undone with it.`)) return revert(v, true); throw new Error("Nothing was undone."); }
    return r; }), r => r && r.version ? `Undone. The ontology is now version ${r.version}.` : null);
  return html`<${Loading} state=${state}>${list => { if (!list.length) return html`<div class="panel empty"><b>No versions yet</b>The first discovery run, or your first edit, creates version 0.1.0.</div>`;
    const cur = list.find(v => v.version === id) || list[0];
    return html`<div class="hist"><div class="versions">${list.map(v => html`<button aria-pressed=${v.version === cur.version} onClick=${() => go("history", v.version)}>
        <b>${v.version}</b><small>${v.kind === "discovery" ? "Agents: discovery" : v.kind === "revert" ? `Undo by ${v.author}` : v.kind === "curator" ? `${v.author}, by request` : v.author || "edit"}</small>
        <small>${plural(v.ops, "change")}, ${when(v.created_at)}</small></button>`)}</div>
      <div><div class="row" style="margin-bottom:12px"><div class="grow"><h2>Version ${cur.version}</h2><span class="dim small">${(cur.rationale || "").replace(/ ?\bcha_\w+/, "")}${cur.rationale ? ". " : ""}Compared with ${cur.previous}.</span></div>
          <a class="btn sm" href=${href("ontology", null, cur.version === graph.version ? null : { version: cur.version })}>Open this version</a>
          ${cur.changeset_id && cur.status !== "reverted" && cur.kind !== "revert" && html`<button class="btn sm danger" onClick=${() => confirm(`Undo everything version ${cur.version} changed? This adds a new version; nothing is erased.`) && revert(cur)}>Undo this version</button>`}
          ${cur.status === "reverted" && html`<span class="tag">undone later</span>`}</div>
        <${Diff} v=${cur} graph=${graph} key=${cur.version}/></div></div>`; }}<//>`;
}

function Log({ query }) {
  const layer = query.layer || "", people = query.people === "1";
  const [pages, setPages] = useState([]);
  const state = useData(() => { setPages([]); return api("/ui/history", { params: { layer, humans_only: people || null, limit: 40 } }); }, [layer, people]);
  const more = async before => { const r = await api("/ui/history", { params: { layer, humans_only: people || null, limit: 40, before } }); setPages(p => [...p, r]); };
  const set = patch => go("history", null, { tab: "log", layer, people: people ? "1" : "", ...patch });
  return html`<div>
    <div class="toolbar"><div class="seg">${[["", "Everything"], ["tbox", "Ontology"], ["abox", "Entities and facts"]].map(([k, l]) => html`<button aria-pressed=${layer === k} onClick=${() => set({ layer: k })}>${l}</button>`)}</div>
      <label class="row" style="gap:5px"><input type="checkbox" checked=${people} onChange=${e => set({ people: e.target.checked ? "1" : "" })}/>Only changes made by people</label></div>
    <${Loading} state=${state}>${first => { const all = [first, ...pages], items = all.flatMap(p => p.items), next = all[all.length - 1].next_before;
      if (!items.length) return html`<div class="panel empty"><b>${people ? "No one has changed anything yet" : "Nothing has happened yet"}</b>${people ? "Edits, merges, accepts and rejects made by people will be listed here." : "Ingest sources and run the agents to get started."}</div>`;
      return html`<div class="log" style="max-width:900px">${items.map(g => html`<div class="g" key=${g.seq}><div><div class="who"><span class=${g.author_kind === "human" ? "human-dot" : "agent-dot"}></span>${g.author_kind === "human" ? g.author : "Agents"}</div>
          <div class="when">${when(g.at)}${g.version ? `, v${g.version}` : ""}</div></div>
        <div>${g.count > 4 ? html`<details><summary>${summary(g)}</summary><ul>${g.entries.map(e => html`<li>${e.text}</li>`)}${g.count > g.entries.length && html`<li>and ${g.count - g.entries.length} more</li>`}</ul></details>`
          : html`<ul style="margin:0;color:var(--ink)">${g.entries.map(e => html`<li>${e.entity ? html`<a href=${href("entities", e.entity)}>${e.text}</a>` : e.text}</li>`)}</ul>`}</div></div>`)}
        ${next && html`<p style="padding:12px 0"><button class="btn" onClick=${() => more(next)}>Show earlier changes</button></p>`}</div>`; }}<//>
  </div>`;
}
const NOUN = { assert: ["fact recorded", "facts recorded"], add_entity: ["entity added", "entities added"], add_class: ["class added", "classes added"], add_property: ["property added", "properties added"],
  supersede: ["value replaced", "values replaced"], approve: ["fact accepted", "facts accepted"], retract: ["fact rejected", "facts rejected"], merge_entities: ["entity merged", "entities merged"] };
const summary = g => Object.entries(g.kinds).map(([k, n]) => NOUN[k] ? `${n} ${NOUN[k][n === 1 ? 0 : 1]}` : `${n} × ${k.replace(/_/g, " ")}`).join(", ");

function Compare({ query, graph }) {
  const versions = useData(() => api("/ui/versions"), []);
  return html`<${Loading} state=${versions}>${list => { if (!list.length) return html`<div class="panel empty"><b>Nothing to compare yet</b>There is only the empty starting point.</div>`;
    const all = [...list.map(v => v.version), "0.0.0"], to = query.to || all[0], from = query.from || all[Math.min(all.length - 1, 1)];
    const set = patch => go("history", null, { tab: "compare", from, to, ...patch });
    return html`<div style="max-width:900px"><div class="toolbar"><span class="dim">From</span><select class="field" value=${from} onChange=${e => set({ from: e.target.value })} aria-label="From version">${all.map(v => html`<option value=${v}>${v === "0.0.0" ? "the start (empty)" : "version " + v}</option>`)}</select>
        <span class="dim">to</span><select class="field" value=${to} onChange=${e => set({ to: e.target.value })} aria-label="To version">${all.filter(v => v !== "0.0.0").map(v => html`<option value=${v}>version ${v}${v === all[0] ? " (latest)" : ""}</option>`)}</select>
        <button class="btn sm quiet" onClick=${() => set({ from: to, to: from === "0.0.0" ? to : from })}>Swap</button></div>
      <${CompareBody} from=${from} to=${to} key=${from + to}/></div>`; }}<//>`;
}

function CompareBody({ from, to }) {
  const state = useData(() => api("/ui/team/compare", { params: { frm: from, to } }), [from, to]);
  return html`<${Loading} state=${state}>${d => { const s = d.summary;
    return html`<div><div class="tiles" style="margin-bottom:14px">
        <div class="tile"><b class="num">${s.added}</b><span>added</span></div><div class="tile"><b class="num">${s.changed}</b><span>changed</span></div><div class="tile"><b class="num">${s.removed}</b><span>retired</span></div>
        <div class="tile"><b class="num">${s.classes[0]} → ${s.classes[1]}</b><span>classes</span></div><div class="tile"><b class="num">${s.properties[0]} → ${s.properties[1]}</b><span>properties</span></div>
        <div class="tile"><b class="num">${s.entities_touched}</b><span>entities under changed classes</span><small>${plural(s.facts_touched, "fact")} under changed properties</small></div></div>
      ${Object.keys(d.people).length > 0 && html`<p class="row dim" style="margin-bottom:12px">Changed by ${Object.entries(d.people).map(([p, n]) => html`<span class="row" style="gap:4px">${p === "Agents" ? html`<span><span class="agent-dot"></span>Agents</span>` : html`<${Person} name=${p}/>`}<span class="num faint">${n}</span></span>`)}</p>`}
      <${DiffLines} d=${d} names=${d.names}/>
      <p class="help" style="margin-top:10px">Counts next to a line are the entities and facts that use that class or property today.</p></div>`; }}<//>`;
}

export function HistoryView({ id, query, graph }) {
  const tab = query.tab || "versions";
  return html`<div>
    <div class="page-head"><div><h1>History</h1><p class="lede">Nothing is ever erased. Every version of the ontology can be opened, compared and undone, and every change to an entity or fact is on record with who made it.</p></div></div>
    <div class="toolbar"><div class="seg"><button aria-pressed=${tab === "versions"} onClick=${() => go("history")}>Ontology versions</button>
      <button aria-pressed=${tab === "compare"} onClick=${() => go("history", null, { tab: "compare" })}>Compare two versions</button>
      <button aria-pressed=${tab === "log"} onClick=${() => go("history", null, { tab: "log" })}>Activity log</button></div></div>
    ${tab === "versions" ? html`<${Versions} id=${id} graph=${graph}/>` : tab === "compare" ? html`<${Compare} query=${query} graph=${graph}/>` : html`<${Log} query=${query}/>`}
  </div>`;
}
