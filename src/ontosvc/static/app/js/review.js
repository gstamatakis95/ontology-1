// Review: the short list of things the agents themselves were unsure about, and the schema changes
// they made. Nothing here blocks anything. It is a to-do list, not a gate.
import { html, useState, api, act, reviewer, useData, Loading, Pager, Status, Conf, Quote, ClassSelect, href, go, plural, when, STATUS_LABEL } from "./ui.js";
import { FactBody } from "./facts.js";

const KIND = { assertion: "Low confidence", audit: "Spot checks", conflict: "Conflicting values", violation: "Breaks a rule", retype: "Class in doubt", lock_conflict: "Clashes with your edits" };
const KIND_HELP = {
  assertion: "The agents extracted this but were not sure. It is live; confirm or fix it.",
  audit: "A random sample of confident facts. Your answers teach the service how far to trust its own confidence.",
  conflict: "Two sources disagree about a value that can only have one.",
  violation: "This fact does not fit the ontology as it now stands.",
  retype: "The same name was seen under two classes.",
  lock_conflict: "The agents wanted to change something you locked. Nothing was changed.",
};
const decide = (id, action, extra, done) => act(() => api(`/review/items/${id}/decision`, { method: "POST", body: { action, reviewer: reviewer(), ...extra } }), done);

function Item({ it, graph }) {
  const [cls, setCls] = useState(it.suggested ? it.suggested.id : "");
  return html`<div class="panel" style="padding:12px 14px">
    <div class="row" style="margin-bottom:6px"><span class="tag flag">${KIND[it.kind] || it.kind}</span><span class="grow"></span>
      <button class="btn sm quiet" title="Take it off this list without deciding" onClick=${() => decide(it.id, "defer", {}, "Set aside")}>Set aside</button></div>
    ${it.fact && html`<div><${FactBody} f=${it.fact} properties=${graph.properties}/>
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
      <div class="toolbar"><div class="seg"><button aria-pressed=${!kind} onClick=${() => go("review", null, {})}>All<span class="n">${total}</span></button>
        ${Object.keys(KIND).filter(k => kinds[k]).map(k => html`<button aria-pressed=${kind === k} onClick=${() => go("review", null, { kind: k })}>${KIND[k]}<span class="n">${kinds[k]}</span></button>`)}</div></div>
      ${kind && html`<p class="help" style="margin-bottom:10px">${KIND_HELP[kind]}</p>`}
      ${d.items.length ? html`<div class="stack" style="max-width:860px">${d.items.map(it => html`<${Item} key=${it.id} it=${it} graph=${graph}/>`)}</div>`
        : html`<div class="panel empty"><b>Nothing needs a look</b>The agents have no open doubts. You can still browse the facts and correct anything you spot.</div>`}
      <${Pager} total=${d.total} offset=${offset} limit=${limit} noun="item" onChange=${o => go("review", null, { kind, offset: o })}/></div>`; }}<//>`;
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

export function ReviewView({ id, query, graph }) {
  const tab = query.tab || (id ? "schema" : "queue");
  return html`<div>
    <div class="page-head"><div><h1>Review</h1><p class="lede">A to-do list, not a gate. Everything below is already live and usable; this is where the agents point at what they were least sure about.</p></div></div>
    <div class="toolbar"><div class="seg"><button aria-pressed=${tab === "queue"} onClick=${() => go("review", null, {})}>Facts and entities</button>
      <button aria-pressed=${tab === "schema"} onClick=${() => go("review", null, { tab: "schema" })}>Schema changes</button></div></div>
    ${tab === "queue" ? html`<${Queue} query=${query} graph=${graph}/>` : html`<${ChangeSets} id=${id} graph=${graph}/>`}
  </div>`;
}
