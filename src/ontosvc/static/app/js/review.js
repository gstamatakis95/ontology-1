// Review: the short list of things the agents themselves were unsure about, and the schema changes
// they made. Nothing here blocks anything. It is a to-do list, not a gate.
import { html, useState, api, act, reviewer, useData, Loading, Pager, Status, Conf, Quote, ClassSelect, href, go, plural, when, STATUS_LABEL } from "./ui.js";
import { FactBody, Triple } from "./facts.js";
import { DuplicateItem, ContradictionItem } from "./knowledge.js";
import { useTeam, Avatar, Marks } from "./team.js";
import { ActiveScore, LearnChip, LearnStrip } from "./learn.js";

const KIND = { assertion: "Low confidence", audit: "Spot checks", conflict: "Conflicting values", violation: "Breaks a rule", retype: "Class in doubt", lock_conflict: "Clashes with your edits",
  duplicate: "Possible duplicates", contradiction: "Possibly out of date" };
const KIND_HELP = {
  assertion: "The agents extracted this but were not sure. It is live; confirm or fix it.",
  audit: "A random sample of confident facts. Your answers teach the service how far to trust its own confidence.",
  conflict: "Two sources disagree about a value that can only have one.",
  violation: "This fact does not fit the ontology as it now stands.",
  retype: "The same name was seen under two classes.",
  lock_conflict: "The agents wanted to change something you locked. Nothing was changed.",
  duplicate: "Two entities that may be the same thing under two names. Strong matches are merged on their own; these need a person.",
  contradiction: "A newer fact seems to end an older one, but the agents could not act on it themselves.",
};
const decide = (id, action, extra, done) => act(() => api(`/review/items/${id}/decision`, { method: "POST", body: { action, reviewer: reviewer(), ...extra } }), done);

function Item({ it, graph }) {
  const [cls, setCls] = useState(it.suggested ? it.suggested.id : "");
  return html`<div class="panel" style="padding:12px 14px">
    <div class="row" style="margin-bottom:6px"><span class="tag flag">${KIND[it.kind] || it.kind}</span><span class="grow"></span>
      <button class="btn sm quiet" title="Take it off this list without deciding" onClick=${() => decide(it.id, "defer", {}, "Set aside")}>Set aside</button></div>
    ${it.kind === "duplicate" && html`<${DuplicateItem} it=${it} decide=${decide}/>`}
    ${it.kind === "contradiction" && html`<${ContradictionItem} it=${it} decide=${decide}/>`}
    ${it.fact && it.kind !== "contradiction" && html`<div><${FactBody} f=${it.fact} properties=${graph.properties}/>
      <div class="row" style="margin-top:10px"><button class="btn primary sm" onClick=${() => decide(it.id, "accept", {}, "Accepted")}>Accept</button>
        <button class="btn sm danger" onClick=${() => decide(it.id, "reject", { reason: "not_stated" }, "Rejected. The agents will not extract it again.")}>Reject</button>
        <span class="help">or use Edit to correct it</span></div></div>`}
    ${it.kind === "retype" && it.entity && html`<div><p><a class="name" href=${href("entities", it.entity.id)}>${it.entity.name}</a> is filed as <b>${it.entity.class}</b>${it.suggested ? html`, but it was also described as <b>${it.suggested.label}</b>` : ""}.</p>
      <div class="row" style="margin-top:8px"><${ClassSelect} classes=${graph.classes} value=${cls} onChange=${setCls} any="Choose a class"/>
        <button class="btn primary sm" disabled=${!cls} onClick=${() => decide(it.id, "edit", { edit: { class_id: cls } }, "Changed the class")}>Use this class</button>
        <button class="btn sm" onClick=${() => decide(it.id, "reject", {}, `Kept as ${it.entity.class}`)}>Keep ${it.entity.class}</button></div></div>`}
    ${it.kind === "lock_conflict" && html`<div><p>The agents proposed: <b>${it.text}</b></p>
      <div class="row" style="margin-top:8px"><button class="btn primary sm" onClick=${() => decide(it.id, "accept", {}, "Applied")}>Apply it anyway</button>
        <button class="btn sm" onClick=${() => decide(it.id, "reject", {}, "Kept your version. It will not be proposed again.")}>Keep my version</button></div></div>`}
  </div>`;
}

function Queue({ query, graph }) {
  const kind = query.kind || "", offset = +(query.offset || 0), limit = 20;
  const state = useData(() => api("/ui/queue", { params: { kind, offset, limit } }), [kind, offset]);
  return html`<${Loading} state=${state}>${d => { const kinds = d.facets.kind, total = Object.values(kinds).reduce((a, b) => a + b, 0);
    return html`<div>
      <div class="toolbar"><div class="seg"><button aria-pressed=${!kind} onClick=${() => go("review", null, { tab: "doubts" })}>All<span class="n">${total}</span></button>
        ${Object.keys(KIND).filter(k => kinds[k]).map(k => html`<button aria-pressed=${kind === k} onClick=${() => go("review", null, { tab: "doubts", kind: k })}>${KIND[k]}<span class="n">${kinds[k]}</span></button>`)}</div></div>
      ${kind && html`<p class="help" style="margin-bottom:10px">${KIND_HELP[kind]}</p>`}
      ${d.items.length ? html`<div class="stack" style="max-width:860px">${d.items.map(it => html`<${Item} key=${it.id} it=${it} graph=${graph}/>`)}</div>`
        : html`<div class="panel empty"><b>Nothing needs a look</b>The agents have no open doubts. You can still browse the facts and correct anything you spot.</div>`}
      <${Pager} total=${d.total} offset=${offset} limit=${limit} noun="item" onChange=${o => go("review", null, { tab: "doubts", kind, offset: o })}/></div>`; }}<//>`;
}

const SET_STATUS = { applied: "Live, not reviewed", partially_reviewed: "Live, partly reviewed", reviewed: "Reviewed", accepted: "Applied", rejected: "Rejected", reverted: "Undone", proposed: "Waiting for a decision", partially_decided: "Partly decided" };
const OP_TAG = { applied: "UNREVIEWED", proposed: "UNREVIEWED", accepted: "ACCEPTED", edited: "REVIEWED", rejected: "REJECTED" };
const REJECT = { not_relevant: "Not relevant to us", duplicate: "Duplicates something else", wrong_type: "Wrong kind of thing", other: "Another reason" };

function ChangeSet({ id, graph }) {
  const state = useData(() => api(`/ui/changesets/${id}`), [id]);
  const post = (body, done) => act(() => api(`/changesets/${id}/decisions`, { method: "POST", body: { reviewer: reviewer(), ...body } })
    .then(r => { if (r.failed && r.failed.length) throw new Error(r.failed[0].error); return r; }), done);
  const [rename, setRename] = useState(null);
  return html`<${Loading} state=${state}>${cs => { const open = ["applied", "partially_reviewed", "proposed", "partially_decided"].includes(cs.status);
    const todo = cs.ops.filter(o => o.status === "applied" || o.status === "proposed");
    return html`<div>
      <div class="row" style="margin-bottom:10px"><div class="grow"><h2>${cs.rationale || cs.kind}</h2>
        <span class="dim small">${SET_STATUS[cs.status] || cs.status}, by ${cs.author} ${when(cs.created_at)}${cs.version_after ? `, made version ${cs.version_after}` : ""}</span></div>
        ${open && todo.length > 0 && html`<button class="btn primary" onClick=${() => post({ accept_rest: true }, `Accepted the remaining ${plural(todo.length, "change")}`)}>Accept the remaining ${todo.length}</button>`}</div>
      <div class="panel"><table class="list"><thead><tr><th>Change</th><th style="width:38%">Seen in</th><th>Confidence</th><th>Decision</th></tr></thead><tbody>
        ${cs.ops.map(o => { const can = open && (o.status === "applied" || o.status === "proposed"), adds = o.op.op === "add_class" || o.op.op === "add_property";
          return html`<tr key=${o.id} class=${o.status === "rejected" || o.status === "skipped" ? "gone" : ""}>
          <td>${o.target_kind ? html`<a class="name" href=${href("ontology", o.target)}>${o.text}</a>` : html`<span class="name">${o.text}</span>`}
            ${o.op.definition && html`<div class="def" style="font-size:15px">${o.op.definition}</div>`}
            ${o.note && html`<div class="help">${o.note}</div>`}
            ${rename === o.id && html`<form class="row" style="margin-top:6px" onSubmit=${e => { e.preventDefault(); const v = e.target.elements.label.value.trim(); if (v) post({ decisions: [{ op_id: o.id, action: "edit", op: { label: v } }] }, `Renamed to “${v}”`).then(() => setRename(null)); }}>
              <input class="field" name="label" value=${o.op.label} aria-label="New name"/><button class="btn sm primary">Save name</button><button type="button" class="btn sm quiet" onClick=${() => setRename(null)}>Cancel</button></form>`}</td>
          <td>${o.evidence.slice(0, 1).map(ev => html`<${Quote} ev=${ev}/>`)}${o.support > 1 && html`<span class="faint small">seen ${o.support} times</span>`}</td>
          <td><${Conf} value=${o.confidence}/></td>
          <td class="decide">${can ? html`<div class="row" style="gap:4px;flex-wrap:nowrap"><button class="btn sm" onClick=${() => post({ decisions: [{ op_id: o.id, action: "accept" }] }, "Accepted")}>Accept</button>
              ${adds && html`<button class="btn sm" onClick=${() => setRename(o.id)}>Rename</button>`}
              <select class="field" style="padding:2px 6px;font-size:12.5px;width:86px" value="" aria-label="Reject" onChange=${e => e.target.value && post({ decisions: [{ op_id: o.id, action: "reject", reason: e.target.value }] }, "Rejected and undone. It will not be proposed again.")}>
                <option value="">Reject</option>${Object.entries(REJECT).map(([k, v]) => html`<option value=${k}>${v}</option>`)}</select></div>`
            : OP_TAG[o.status] ? html`<${Status} status=${OP_TAG[o.status]}/>` : html`<span class="dim small">${o.status}</span>`}</td></tr>`; })}
      </tbody></table></div></div>`; }}<//>`;
}

function ChangeSets({ id, graph }) {
  const state = useData(() => api("/ui/changesets"), []);
  return html`<${Loading} state=${state}>${list => { const sets = list.filter(c => c.kind === "discovery" || c.kind === "curator"); const cur = id || (sets[0] && sets[0].id);
    if (!sets.length) return html`<div class="panel empty"><b>No schema changes yet</b>When the agents propose classes or properties from new sources, they are applied at once and listed here for you to confirm or correct.</div>`;
    return html`<div class="hist"><div class="versions">${sets.map(c => html`<button aria-pressed=${c.id === cur} onClick=${() => go("review", c.id, { tab: "schema" })}>
        <b>${c.version_after ? "v" + c.version_after : "draft"}</b><small>${SET_STATUS[c.status] || c.status}</small><small>${plural(c.op_count, "change")}, ${when(c.created_at)}</small></button>`)}</div>
      <div>${cur && html`<${ChangeSet} id=${cur} graph=${graph} key=${cur}/>`}</div></div>`; }}<//>`;
}

// ---- what to review next: everything unreviewed, ordered by uncertainty, impact and known trouble -------
const tagIt = (kind, id, review, done) => act(() => api("/review/tags", { method: "POST", body: { kind, id, review, reviewer: reviewer() } }), done);
const NKIND = { fact: "Facts", entity: "Entities", class: "Classes", property: "Properties" };

function Score({ it }) {
  const p = it.parts;
  return html`<div class="score" title=${`Score ${it.score} of 100\nUncertainty ${p.uncertainty} (weight 0.45)\nImpact ${p.impact} (weight 0.25)\nRisk ${p.risk} (weight 0.30)`}>
    <b class="num">${it.score}</b><i><u style="width:${45 * p.uncertainty}%" class="s-u"></u><u style="width:${25 * p.impact}%" class="s-i"></u><u style="width:${30 * p.risk}%" class="s-r"></u></i></div>`;
}

function NextItem({ it, graph, me }) {
  const label = it.fact ? `${(it.fact.subject || {}).name || ""}, ${it.fact.property.label}` : it.entity ? it.entity.name : it.element.label;
  const take = () => act(() => api("/ui/team/assign", { method: "POST", body: { items: [{ kind: it.kind, id: it.id }], assignee: me } }), "It is yours");
  return html`<div class="panel next">${it.learn ? html`<${ActiveScore} it=${it}/>` : html`<${Score} it=${it}/>`}
    <div style="min-width:0">
      <div class="row" style="gap:5px;margin-bottom:5px"><span class="tag class">${it.kind}</span><${LearnChip} it=${it}/>${it.spot && html`<span class="tag spot" title="Drawn at random. Spot checks tell the service how right the facts it does not suspect are.">spot check</span>`}${it.reasons.map(r => html`<span class="tag why">${r}</span>`)}<span class="grow"></span>
        ${it.owner && html`<span class="faint small">owner ${it.owner}</span>`}${!it.fact && html`<${Marks} kind=${it.kind} id=${it.id} label=${label}/>`}
        ${me && it.assignee !== me && html`<button class="btn sm quiet" onClick=${take}>Take it</button>`}</div>
      ${it.fact && html`<${FactBody} f=${it.fact} properties=${graph.properties}/>
        <div class="row" style="margin-top:9px"><button class="btn primary sm" onClick=${() => tagIt("fact", it.id, "ACCEPTED", "Accepted")}>Accept</button>
          <button class="btn sm danger" onClick=${() => tagIt("fact", it.id, "REJECTED", "Rejected. The agents will not extract it again.")}>Reject</button>
          <span class="help">or use Edit to correct it. Either way the queue re-scores the rest.</span></div>`}
      ${it.entity && html`<div><a class="name" href=${href("entities", it.entity.id)}>${it.entity.name}</a> <a class="tag class" href=${href("ontology", it.entity.class_id)}>${it.entity.class}</a>
        <span class="dim small"> ${plural(it.entity.facts, "fact")}${it.entity.aliases.length ? `, also called ${it.entity.aliases.slice(0, 3).join(", ")}` : ""}</span></div>`}
      ${it.element && html`<div><a class="name" href=${href("ontology", it.element.id)}>${it.element.label}</a> <span class="dim small">${it.element.hint}</span>
        <div class="def" style="font-size:15px">${it.element.definition || html`<span class="faint">No definition yet.</span>`}</div></div>`}
      ${!it.fact && html`<div class="row" style="margin-top:8px"><button class="btn primary sm" onClick=${() => tagIt(it.kind, it.id, "ACCEPTED", "Accepted")}>Accept as it is</button>
        <a class="btn sm" href=${it.entity ? href("entities", it.id) : href("ontology", it.id)}>Open to check or fix</a>
        <button class="btn sm danger" onClick=${() => confirm(`Reject “${label}”? It is taken out of the live data and not proposed again.`) && tagIt(it.kind, it.id, "REJECTED", "Rejected")}>Reject</button></div>`}
    </div></div>`;
}

function Next({ query, graph }) {
  const t = useTeam();
  const scope = query.scope || "all", kind = query.kind || "", offset = +(query.offset || 0), limit = 15, order = query.order || "";
  const state = useData(() => api("/ui/team/queue", { params: { scope, kind, offset, limit, order: order || "active" } }), [scope, kind, offset, order, t.me && t.me.name]);
  const set = patch => go("review", null, { scope, kind, order, ...patch });
  const me = t.me && t.me.member ? t.me.name : "";
  return html`<${Loading} state=${state}>${d => { const kinds = d.facets.kind, total = Object.values(kinds).reduce((a, b) => a + b, 0);
    return html`<div>
      <div class="toolbar"><div class="seg">${[["all", "Everyone's"], ["mine", "Mine"], ["unassigned", "Not assigned"]].map(([k, l]) => html`<button aria-pressed=${scope === k} onClick=${() => set({ scope: k })}>${l}</button>`)}</div>
        <div class="seg"><button aria-pressed=${!kind} onClick=${() => set({ kind: "" })}>All<span class="n">${total}</span></button>
          ${Object.keys(NKIND).filter(k => kinds[k]).map(k => html`<button aria-pressed=${kind === k} onClick=${() => set({ kind: k })}>${NKIND[k]}<span class="n">${kinds[k]}</span></button>`)}</div></div>
      <${LearnStrip} learned=${d.learned} order=${d.order} onOrder=${o => set({ order: o, offset: 0 })}/>
      <p class="help" style="margin-bottom:10px;max-width:92ch">${d.order === "active" ? html`Ordered so that a minute of your time removes the most doubt. For a fact the score adds the chance it is wrong, weighed by what depends on it <i class="sw s-u"></i>, what your answer would teach about similar facts <i class="sw s-l"></i>, and known trouble such as a conflict or a single source <i class="sw s-r"></i>.`
        : html`The score adds how unsure the agents were <i class="sw s-u"></i>, how much depends on the item <i class="sw s-i"></i>, and known trouble such as a conflict or a single source <i class="sw s-r"></i>.`}
        ${scope === "mine" ? " Mine means assigned to you, or in a class you own." : ""}</p>
      ${d.items.length ? html`<div class="stack" style="max-width:940px">${d.items.map(it => html`<${NextItem} key=${it.id} it=${it} graph=${graph} me=${me}/>`)}</div>`
        : html`<div class="panel empty"><b>${scope === "mine" ? "Nothing of yours is waiting" : "Everything has been reviewed"}</b>${scope === "mine" ? "Nothing unreviewed is assigned to you or sits in a class you own. Look at everyone's queue to help out." : "New sources will add to this list."}</div>`}
      <${Pager} total=${d.total} offset=${offset} limit=${limit} noun="item" onChange=${o => set({ offset: o })}/></div>`; }}<//>`;
}

// ---- conflicts: where the data disagrees with itself ---------------------------------------------------
function ValueGroup({ g }) {
  const keep = f => act(() => api("/review/tags/bulk", { method: "POST", body: { items: [{ kind: "fact", id: f.id, review: "ACCEPTED", reviewer: reviewer() },
    ...g.facts.filter(x => x.id !== f.id).map(x => ({ kind: "fact", id: x.id, review: "REJECTED", reviewer: reviewer() }))] } }), "Kept that one and rejected the rest");
  return html`<div class="panel" style="padding:12px 14px"><div class="row" style="margin-bottom:4px"><a class="name" href=${href("entities", g.subject.id)}>${g.subject.name}</a><span class="dim">${g.property.label}</span><span class="grow"></span><span class="faint small">${g.why}</span></div>
    ${g.facts.map(f => html`<div class="versus"><div style="min-width:0"><${Triple} f=${f}/><div class="row" style="margin-top:3px"><${Conf} value=${f.confidence}/><${Marks} kind="fact" id=${f.id} label=${`${g.subject.name}, ${g.property.label}`}/></div>
        ${(f.evidence || []).slice(0, 1).map(ev => html`<${Quote} ev=${ev} factId=${f.id}/>`)}</div>
      <button class="btn sm" onClick=${() => keep(f)}>Keep this one</button></div>`)}</div>`;
}

function Conflicts() {
  const state = useData(() => api("/ui/team/conflicts"), []);
  const merge = (a, b) => act(() => api("/ui/entities/merge", { method: "POST", body: { target: a.id, sources: [b.id], reviewer: reviewer() } }), `Merged “${b.name}” into “${a.name}”`);
  const apart = (a, b) => act(() => api("/ui/entities/not-duplicate", { method: "POST", body: { a: a.id, b: b.id, reviewer: reviewer() } }), "Noted. The agents will keep these two apart.");
  const mergeEl = (a, b) => confirm(`Merge “${b.label}” into “${a.label}”? Its facts and entities move over; the name stays as an alias.`) &&
    act(() => api("/ontology/ops", { method: "POST", body: { ops: [{ op: "merge", source: b.id, target: a.id }], reviewer: reviewer(), rationale: "duplicate" } }).then(r => { if (r.failed.length) throw new Error(r.failed[0].error); return r; }), `Merged. The ontology is now a new version.`);
  return html`<${Loading} state=${state}>${d => !d.total ? html`<div class="panel empty"><b>No conflicts</b>No value contradicts another, no two entities look like the same thing, and no two classes share a name.</div>` : html`<div class="stack" style="max-width:940px;gap:22px">
    ${d.values.length + d.contradictions.length > 0 && html`<section><h2>Facts that cannot all be true <span class="dim num">${d.values.length + d.contradictions.length}</span></h2>
      <p class="help" style="margin:2px 0 10px">Read the sources and keep the right one. The others are rejected and the agents learn from it.</p>
      <div class="stack">${[...d.values, ...d.contradictions].map(g => html`<${ValueGroup} g=${g}/>`)}</div></section>`}
    ${d.duplicates.length > 0 && html`<section><h2>Entities that may be the same thing <span class="dim num">${d.duplicates.length}</span></h2>
      <p class="help" style="margin:2px 0 10px">Merging moves the facts and mentions over and keeps the other name as an alias. Saying they are different stops the agents from merging them later.</p>
      <div class="panel"><table class="list"><tbody>${d.duplicates.map(p => html`<tr><td><a class="name" href=${href("entities", p.a.id)}>${p.a.name}</a> <span class="tag class">${p.a.class}</span></td>
        <td><a class="name" href=${href("entities", p.b.id)}>${p.b.name}</a> <span class="tag class">${p.b.class}</span></td><td class="num dim" title="How alike the names are">${Math.round(p.score * 100)}% alike</td>
        <td class="decide"><button class="btn sm" onClick=${() => merge(p.a, p.b)}>Merge into ${p.a.name.length > 18 ? "the first" : p.a.name}</button> <button class="btn sm quiet" onClick=${() => apart(p.a, p.b)}>Different</button></td></tr>`)}</tbody></table></div></section>`}
    ${d.schema.length > 0 && html`<section><h2>Classes and properties that overlap <span class="dim num">${d.schema.length}</span></h2>
      <div class="panel"><table class="list"><tbody>${d.schema.map(p => html`<tr><td><a class="name" href=${href("ontology", p.a.id)}>${p.a.label}</a><div class="def" style="font-size:14.5px">${p.a.definition}</div></td>
        <td><a class="name" href=${href("ontology", p.b.id)}>${p.b.label}</a><div class="def" style="font-size:14.5px">${p.b.definition}</div></td><td class="dim small">Two ${p.kind === "class" ? "classes" : "properties"} ${p.why}</td>
        <td class="decide"><button class="btn sm" onClick=${() => mergeEl(p.a, p.b)}>Merge</button> <a class="btn sm quiet" href=${href("proposals", "new", { action: "merge", target: p.b.id })}>Propose</a></td></tr>`)}</tbody></table></div></section>`}
    ${d.locks.length > 0 && html`<section><h2>Agent changes that clash with a person's edit <span class="dim num">${d.locks.length}</span></h2>
      <p class="help" style="margin:2px 0 8px">Nothing was changed. <a class="link" href=${href("review", null, { tab: "doubts", kind: "lock_conflict" })}>Decide them in the agents' doubts</a>.</p>
      ${d.locks.map(l => html`<div class="row" style="padding:5px 0;border-bottom:1px solid var(--line-2)">${l.text}<span class="faint small">${when(l.at)}</span></div>`)}</section>`}
  </div>`}<//>`;
}

export function ReviewView({ id, query, graph }) {
  const tab = query.tab || (id ? "schema" : "next");
  const con = useData(() => api("/ui/team/conflicts").then(d => d.total), []);
  return html`<div>
    <div class="page-head"><div><h1>Review</h1><p class="lede">A to-do list, not a gate. Everything below is already live and usable; this is where to spend attention first.</p></div></div>
    <div class="toolbar"><div class="seg"><button aria-pressed=${tab === "next"} onClick=${() => go("review", null, {})}>What to review next</button>
      <button aria-pressed=${tab === "doubts"} onClick=${() => go("review", null, { tab: "doubts" })}>The agents' doubts</button>
      <button aria-pressed=${tab === "conflicts"} onClick=${() => go("review", null, { tab: "conflicts" })}>Conflicts${con.data ? html`<span class="n">${con.data}</span>` : null}</button>
      <button aria-pressed=${tab === "schema"} onClick=${() => go("review", null, { tab: "schema" })}>Schema changes</button></div></div>
    ${tab === "next" ? html`<${Next} query=${query} graph=${graph}/>` : tab === "doubts" ? html`<${Queue} query=${query} graph=${graph}/>` : tab === "conflicts" ? html`<${Conflicts}/>` : html`<${ChangeSets} id=${id} graph=${graph}/>`}
  </div>`;
}
