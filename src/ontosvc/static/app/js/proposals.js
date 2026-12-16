// Proposals: a schema change put up for discussion before anyone applies it. Direct edits stay possible for
// stewards; a proposal is for the change that deserves a second opinion, and for people who may not edit.
import { html, useState, useEffect, api, act, useData, Loading, ClassSelect, href, go, plural, when, toast } from "./ui.js";
import { useTeam, Avatar, Person, Discussion } from "./team.js";

const STATUS = { open: "Open", applied: "Applied", declined: "Declined", withdrawn: "Withdrawn" };
const ACTIONS = { rename: "Rename", set_definition: "Rewrite the definition of", set_parent: "Move a class under another", merge: "Merge one into another", deprecate: "Retire",
  add_class: "Add a class", add_property: "Add a property" };
const DATATYPES = ["string", "number", "integer", "date", "money", "boolean"];
const FIELD = { label: "name", definition: "definition", parent: "parent class", aliases: "other names", domain: "belongs to", range: "points to", cardinality: "how many values", status: "status", merged_into: "merged into" };

export function DiffLines({ d, names = {} }) {
  if (!d) return null;
  const show = v => v == null || v === "" ? "nothing" : Array.isArray(v) ? (v.length ? v.map(x => names[x] || x).join(", ") : "none") : typeof v === "boolean" ? (v ? "on" : "off") : names[v] || String(v);
  const quiet = f => !["origin", "examples", "locked"].includes(f);
  const imp = x => x.impact && (x.impact.entities || x.impact.facts) ? html` <span class="faint small">${[x.impact.entities && plural(x.impact.entities, "entity", "entities"), x.impact.facts && plural(x.impact.facts, "fact")].filter(Boolean).join(", ")}</span>` : null;
  return html`<div class="diff">
    ${d.added.map(x => html`<div class="add"><b>+</b><span><span class="name">${x.label}</span> <span class="dim">new ${"domain" in x ? "property" : "class"}${x.parent ? `, a kind of ${names[x.parent] || x.parent}` : ""}${"domain" in x ? `, from ${names[x.domain] || x.domain} to ${names[x.range] || x.range}` : ""}</span>${imp(x)}
      ${x.definition && html`<div class="small read">${x.definition}</div>`}</span></div>`)}
    ${d.changed.map(x => html`<div class="chg"><b>~</b><span><a class="name" href=${href("ontology", x.id)}>${x.label}</a>${imp(x)}
      ${Object.entries(x.fields).filter(([f]) => quiet(f)).map(([f, c]) => html`<div class="small">${FIELD[f] || f}: <s>${show(c.from)}</s> to <ins>${show(c.to)}</ins></div>`)}</span></div>`)}
    ${d.removed.map(x => html`<div class="del"><b>−</b><span><a class="name" href=${href("ontology", x.id)}>${x.label}</a> <span class="dim">retired${x.fields.merged_into && x.fields.merged_into.to ? `, merged into ${names[x.fields.merged_into.to] || ""}` : ""}</span>${imp(x)}</span></div>`)}
    ${!d.added.length && !d.changed.length && !d.removed.length && html`<p class="help">Nothing would change.</p>`}</div>`;
}

function ElementSelect({ graph, value, onChange, only }) {
  const live = x => x.status === "accepted";
  return html`<select class="field" value=${value || ""} onChange=${e => onChange(e.target.value)} aria-label="Class or property"><option value="">Choose</option>
    ${only !== "property" && html`<optgroup label="Classes">${graph.classes.filter(live).sort((a, b) => a.label.localeCompare(b.label)).map(c => html`<option value=${c.id}>${c.label}</option>`)}</optgroup>`}
    ${only !== "class" && html`<optgroup label="Properties">${graph.properties.filter(live).sort((a, b) => a.label.localeCompare(b.label)).map(p => html`<option value=${p.id}>${p.label} (${p.domain_label})</option>`)}</optgroup>`}</select>`;
}

function Composer({ graph, query }) {
  const [title, setTitle] = useState(""), [why, setWhy] = useState(""), [ops, setOps] = useState([]), [preview, setPreview] = useState(null);
  const [action, setAction] = useState(query.action || "rename"), [f, setF] = useState({ target: query.target || "" }), [words, setWords] = useState(""), [busy, setBusy] = useState(false);
  const set = patch => setF(x => ({ ...x, ...patch }));
  const isClass = id => graph.classes.some(c => c.id === id);
  const check = async list => { if (!list.length) return setPreview(null); const r = await api("/ui/team/proposals/draft", { method: "POST", body: { ops: list } }).catch(e => ({ problems: [e.message], lines: [], ops: [] })); setPreview(r); return r; };
  const build = () => {
    if (action === "rename") return f.target && f.label && { op: "rename", target: f.target, label: f.label.trim() };
    if (action === "set_definition") return f.target && f.definition && { op: "set_definition", target: f.target, definition: f.definition.trim() };
    if (action === "set_parent") return f.target && { op: "set_parent", target: f.target, parent: f.parent || null };
    if (action === "merge") return f.target && f.into && f.target !== f.into && { op: "merge", source: f.target, target: f.into };
    if (action === "deprecate") return f.target && { op: "deprecate", target: f.target };
    if (action === "add_class") return f.label && { op: "add_class", label: f.label.trim(), definition: (f.definition || "").trim(), parent: f.parent || null };
    if (action === "add_property") return f.label && f.domain && f.range && { op: "add_property", label: f.label.trim(), kind: isClass(f.range) ? "object" : "data", domain: f.domain, range: f.range, definition: (f.definition || "").trim(), cardinality: f.cardinality || "many" };
  };
  const add = async () => { const op = build(); if (!op) return toast("Fill in the change first", true);
    const r = await check([...ops, op]); if (r && r.ops && r.ops.length > ops.length) { setOps(r.ops); setF({}); } else if (r) { toast(r.problems[0] || "That change does not apply", true); check(ops); } };
  const fromWords = async () => { setBusy(true); const r = await api("/ui/team/proposals/draft", { method: "POST", body: { ops, message: words } }).catch(e => ({ problems: [e.message], ops })); setBusy(false);
    if (r.ops.length > ops.length) { setOps(r.ops); setPreview(r); setWords(""); if (!title) setTitle(words.charAt(0).toUpperCase() + words.slice(0, 80).slice(1)); } else toast(r.problems[0] || "No change was recognised", true); };
  const drop = i => { const next = ops.filter((_, j) => j !== i); setOps(next); check(next); };
  const submit = async () => { const r = await act(() => api("/ui/team/proposals", { method: "POST", body: { title, rationale: why, ops } }), "Proposed. Stewards and the owners of what it touches have been told."); if (r) go("proposals", r.id); };
  const needsTarget = !["add_class", "add_property"].includes(action);
  const only = action === "set_parent" ? "class" : null;
  return html`<div class="stack" style="max-width:820px;gap:16px">
    <section class="panel"><header><h2>What should change</h2></header><div class="body stack">
      <div class="editor" style="margin:0"><div class="cols">
        <label>Change<select class="field" value=${action} onChange=${e => { setAction(e.target.value); setF({ target: f.target }); }}>${Object.entries(ACTIONS).map(([k, v]) => html`<option value=${k}>${v}</option>`)}</select></label>
        ${needsTarget && html`<label>${action === "merge" ? "Merge this" : "Which one"}<${ElementSelect} graph=${graph} value=${f.target} only=${only} onChange=${v => set({ target: v })}/></label>`}
        ${action === "rename" && html`<label>New name<input class="field" value=${f.label || ""} onInput=${e => set({ label: e.target.value })}/></label>`}
        ${action === "set_parent" && html`<label>Under<${ClassSelect} classes=${graph.classes.filter(c => c.id !== f.target)} value=${f.parent} onChange=${v => set({ parent: v })} any="Nothing (top level)"/></label>`}
        ${action === "merge" && html`<label>Into<${ElementSelect} graph=${graph} value=${f.into} only=${f.target ? (isClass(f.target) ? "class" : "property") : null} onChange=${v => set({ into: v })}/></label>`}
        ${(action === "add_class" || action === "add_property") && html`<label>Name<input class="field" value=${f.label || ""} onInput=${e => set({ label: e.target.value })}/></label>`}
        ${action === "add_class" && html`<label>A kind of<${ClassSelect} classes=${graph.classes} value=${f.parent} onChange=${v => set({ parent: v })} any="Nothing (top level)"/></label>`}
        ${action === "add_property" && html`<label>Belongs to<${ClassSelect} classes=${graph.classes} value=${f.domain} onChange=${v => set({ domain: v })} any="Choose a class"/></label>
          <label>Points to or holds<select class="field" value=${f.range || ""} onChange=${e => set({ range: e.target.value })}><option value="">Choose</option>
            <optgroup label="Another class">${graph.classes.filter(c => c.status === "accepted").map(c => html`<option value=${c.id}>${c.label}</option>`)}</optgroup>
            <optgroup label="A value">${DATATYPES.map(d => html`<option>${d}</option>`)}</optgroup></select></label>`}
      </div>
      ${["set_definition", "add_class", "add_property"].includes(action) && html`<label>${action === "set_definition" ? "New definition" : "Definition"}<textarea class="field" value=${f.definition || ""} onInput=${e => set({ definition: e.target.value })}></textarea></label>`}
      <div class="row"><button class="btn" onClick=${add}>Add this change</button></div></div>
      <div class="row" style="flex-wrap:nowrap"><input class="field grow" placeholder="Or say it in plain words: merge client into account, then rename region to territory" value=${words} onInput=${e => setWords(e.target.value)} onKeyDown=${e => e.key === "Enter" && words.trim() && fromWords()}/>
        <button class="btn" disabled=${!words.trim() || busy} onClick=${fromWords}>Draft</button></div>
      ${ops.length > 0 && preview && html`<div><h3 style="margin-bottom:6px">${plural(ops.length, "change")} in this proposal</h3>
        ${preview.lines.map((l, i) => html`<div class="row" style="padding:4px 0;border-bottom:1px solid var(--line-2)"><span class="grow">${l.text}</span><button class="btn sm quiet" onClick=${() => drop(i)}>Remove</button></div>`)}
        <h3 style="margin:14px 0 6px">What it would do to the ontology</h3><${DiffLines} d=${preview.diff} names=${preview.names}/>
        <p class="help" style="margin-top:8px">${preview.impact.entities || preview.impact.facts ? `Touches classes and properties used by ${plural(preview.impact.entities, "entity", "entities")} and ${plural(preview.impact.facts, "fact")}. Their data is migrated, not lost.` : "No existing entity or fact is affected."}
          ${preview.locked.length ? ` ${preview.locked.join(", ")} ${preview.locked.length === 1 ? "is" : "are"} locked by a person; applying this changes ${preview.locked.length === 1 ? "it" : "them"} anyway.` : ""}</p></div>`}
    </div></section>
    <section class="panel"><header><h2>Why</h2></header><div class="body editor" style="margin:0;background:none">
      <label>Title<input class="field" value=${title} placeholder="Merge client into account" onInput=${e => setTitle(e.target.value)}/></label>
      <label>Reason, for the people who will decide<textarea class="field" value=${why} placeholder="What goes wrong today, and who is affected" onInput=${e => setWhy(e.target.value)}></textarea></label>
      <div class="row"><button class="btn primary" disabled=${!title.trim() || !ops.length} onClick=${submit}>Propose</button><a class="btn quiet" href=${href("proposals")}>Cancel</a>
        <span class="help">Nothing changes until a steward applies it.</span></div></div></section>
  </div>`;
}

function Detail({ id }) {
  const t = useTeam();
  const state = useData(() => api(`/ui/team/proposals/${id}`), [id]);
  const [note, setNote] = useState("");
  const post = (path, body, done) => act(() => api(`/ui/team/proposals/${id}/${path}`, { method: "POST", body }), done);
  return html`<${Loading} state=${state}>${p => { const open = p.status === "open", me = t.me ? t.me.name : "", mine = (p.votes.find(v => v.member === me) || {}).vote;
    const broken = open && p.preview.lines.filter(l => !l.applies).length;
    return html`<div style="max-width:860px">
      <div class="row" style="align-items:flex-start;margin-bottom:10px"><div class="grow"><h2 style="font-size:21px">${p.title}</h2>
        <div class="row dim small" style="margin-top:4px"><span class="tag ${p.status}">${STATUS[p.status]}</span><${Person} name=${p.author}/><span>proposed ${when(p.created_at)} against version ${p.base_version}</span></div></div></div>
      ${p.rationale && html`<p class="read" style="margin-bottom:14px;font-size:16.5px">${p.rationale}</p>`}
      ${!open && html`<p class="panel" style="padding:8px 12px;margin-bottom:14px">${STATUS[p.status]} by ${p.decided_by} ${when(p.decided_at)}${p.version_after ? html`. It made <a class="link" href=${href("history", p.version_after)}>version ${p.version_after}</a>` : ""}${p.decision_note ? `. “${p.decision_note}”` : "."}</p>`}
      <h3 style="margin-bottom:6px">${plural(p.preview.lines.length, "change")}</h3>
      ${p.preview.lines.map(l => html`<div class="row" style="padding:4px 0;border-bottom:1px solid var(--line-2)"><span class="grow">${l.text}</span>${!l.applies && html`<span class="tag flag">no longer applies</span>`}</div>`)}
      ${open && html`<div style="margin-top:14px"><h3 style="margin-bottom:6px">What it would do now</h3><${DiffLines} d=${p.preview.diff} names=${p.preview.names}/>
        <p class="help" style="margin-top:8px">${p.preview.impact.entities || p.preview.impact.facts ? `Touches what ${plural(p.preview.impact.entities, "entity", "entities")} and ${plural(p.preview.impact.facts, "fact")} use. ` : "No existing entity or fact is affected. "}
          ${p.moved_on ? "The ontology has changed since this was written; the preview is against the current version. " : ""}${broken ? `${plural(broken, "change")} can no longer be applied and would be skipped. ` : ""}
          ${p.preview.locked.length ? `Locked by a person: ${p.preview.locked.join(", ")}.` : ""}</p></div>`}
      <div class="row" style="margin:16px 0 6px"><h3 class="grow">Where people stand</h3></div>
      <div class="row">${p.votes.map(v => html`<span class="vote ${v.vote}"><${Avatar} name=${v.member} size=${20}/>${v.member} ${v.vote === "approve" ? "is in favour" : "asks for changes"}</span>`)}
        ${!p.votes.length && html`<span class="help">Nobody has weighed in yet.</span>`}</div>
      ${open && html`<div class="row" style="margin-top:10px"><div class="seg"><button aria-pressed=${mine === "approve"} onClick=${() => post("vote", { vote: mine === "approve" ? "none" : "approve" }, "Noted")}>In favour</button>
          <button aria-pressed=${mine === "changes"} onClick=${() => post("vote", { vote: mine === "changes" ? "none" : "changes" }, "Noted. Say what should change in the discussion.")}>Needs changes</button></div>
        <span class="grow"></span>
        ${p.author === me && html`<button class="btn" onClick=${() => confirm("Withdraw this proposal?") && post("withdraw", {}, "Withdrawn")}>Withdraw</button>`}</div>
        ${t.me && t.me.can.steward && html`<div class="editor" style="margin-top:14px"><label>Decision note (optional)<input class="field" value=${note} onInput=${e => setNote(e.target.value)}/></label>
          <div class="row"><button class="btn primary" onClick=${() => post("apply", { note }, r => `Applied. The ontology is now version ${r.version}.`)}>Apply to the ontology</button>
            <button class="btn danger" onClick=${() => post("decline", { note }, "Declined")}>Decline</button><span class="help">Applying makes a new version that can be undone from History.</span></div></div>`}`}
      <h3 style="margin:22px 0 8px">Discussion</h3><${Discussion} kind="proposal" id=${id} key=${id}/>
    </div>`; }}<//>`;
}

export function ProposalsView({ id, query, graph }) {
  const status = query.status || "";
  const state = useData(() => api("/ui/team/proposals"), []);
  if (id === "new") return html`<div><div class="page-head"><div><h1>Propose a change</h1><p class="lede">Put a change to the ontology in front of the team before it happens. You see exactly what it would do; a steward applies it once people agree.</p></div></div>
    <${Composer} graph=${graph} query=${query}/></div>`;
  return html`<div>
    <div class="page-head"><div><h1>Proposals</h1><p class="lede">Schema changes put up for discussion. The ontology keeps working as it is while people talk; an applied proposal becomes a new version.</p></div>
      <span class="grow"></span><a class="btn primary" href=${href("proposals", "new")}>Propose a change</a></div>
    <${Loading} state=${state}>${all => { const list = all.filter(p => !status || p.status === status), cur = id || (list[0] && list[0].id), n = s => all.filter(p => p.status === s).length;
      return html`<div><div class="toolbar"><div class="seg"><button aria-pressed=${!status} onClick=${() => go("proposals")}>All<span class="n">${all.length}</span></button>
        ${Object.entries(STATUS).map(([k, l]) => html`<button aria-pressed=${status === k} onClick=${() => go("proposals", null, { status: k })}>${l}<span class="n">${n(k)}</span></button>`)}</div></div>
      ${!list.length ? html`<div class="panel empty"><b>No proposals${status ? " with this status" : " yet"}</b>Use a proposal when a change deserves a second opinion: merging two classes, renaming something many people use, retiring a property. Small fixes can be made directly.</div>`
        : html`<div class="hist"><div class="plist2">${list.map(p => html`<a href=${href("proposals", p.id, status ? { status } : null)} aria-current=${p.id === cur ? "true" : null}><b>${p.title}</b>
            <small><span class="tag ${p.status}">${STATUS[p.status]}</span> ${p.author}, ${when(p.created_at)}</small>
            <small>${plural(p.changes, "change")} · ${p.approvals} in favour${p.objections ? ` · ${p.objections} need changes` : ""} · ${plural(p.comments, "comment")}</small></a>`)}</div>
          <div>${cur && html`<${Detail} id=${cur} key=${cur}/>`}</div></div>`}</div>`; }}<//>
  </div>`;
}
