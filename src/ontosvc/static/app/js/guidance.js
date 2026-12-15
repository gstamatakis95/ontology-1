// Guidance: what the service has learned from people, plain-language edits, and the questions the
// ontology is expected to answer.
import { html, useState, api, act, reviewer, useData, Loading, when, plural, href, toast } from "./ui.js";

const GROUP = { forbid_type: "Schema", forbid_property: "Schema", force_parent: "Schema", rejected_op: "Schema", must_link: "Names", cannot_link: "Names", type_example: "Names", forbid_entity: "Names",
  block_fact: "Facts", predicate_status: "Facts", fact_example: "Facts" };

function Curator() {
  const [msg, setMsg] = useState(""), [draft, setDraft] = useState(null), [busy, setBusy] = useState(false);
  const ask = async () => { setBusy(true); const r = await act(() => api("/curator", { method: "POST", body: { message: msg, reviewer: reviewer() } })); setBusy(false); if (r) setDraft(r); };
  const apply = async () => { const r = await act(() => api(`/curator/${draft.changeset_id}/apply`, { method: "POST", params: { reviewer: reviewer() } }), r => `Applied ${plural(r.applied, "change")}. The ontology is now version ${r.version}.`); if (r) { setDraft(null); setMsg(""); } };
  const d = draft && draft.diff;
  return html`<section class="panel"><header><h2>Ask for a change in plain words</h2></header><div class="body stack">
    <textarea class="field" placeholder="For example: rename client to customer, and make integration a kind of feature" value=${msg} onInput=${e => setMsg(e.target.value)}></textarea>
    <div class="row"><button class="btn primary" disabled=${!msg.trim() || busy} onClick=${ask}>Draft the change</button><span class="help">You see the exact edits before anything is applied.</span></div>
    ${draft && html`<div class="editor" style="margin:0">
      ${draft.problems && draft.problems.length > 0 && html`<p class="err">${draft.problems.join("; ")}</p>`}
      ${draft.ops.length > 0 ? html`<div><p style="margin-bottom:6px"><b>This would make ${plural(draft.ops.length, "change")}:</b></p>
        <div class="diff">${d.added.map(x => html`<div class="add"><b>+</b><span>${x.label}</span></div>`)}
          ${d.changed.map(x => html`<div class="chg"><b>~</b><span>${x.label}: ${Object.keys(x.fields).filter(f => f !== "locked").join(", ")} changed</span></div>`)}
          ${d.removed.map(x => html`<div class="del"><b>−</b><span>${x.label}</span></div>`)}</div>
        <div class="row" style="margin-top:10px"><button class="btn primary" onClick=${apply}>Apply ${plural(draft.ops.length, "change")}</button><button class="btn quiet" onClick=${() => setDraft(null)}>Discard</button></div></div>`
        : html`<p>No edit was recognised in that request. Name the classes or properties as they appear in the ontology.</p>`}</div>`}
  </div></section>`;
}

function Rules() {
  const state = useData(() => api("/ui/rules"), []);
  const [open, setOpen] = useState("");
  return html`<section class="panel"><header><h2 class="grow">What the agents have learned from you</h2></header>
    <${Loading} state=${state}>${rules => { if (!rules.length) return html`<div class="empty"><b>Nothing yet</b>Each correction you make becomes a rule here: a rejected class is not proposed again, a merged name keeps resolving to the same entity, a corrected reading is applied to later documents.</div>`;
      const groups = {}; rules.forEach(r => (groups[GROUP[r.kind] || "Other"] ||= []).push(r));
      return html`<div class="body stack">${Object.entries(groups).map(([g, list]) => html`<div><div class="row"><h3 class="grow">${g}: ${plural(list.length, "rule")}</h3>
          ${list.length > 6 && html`<button class="link small" onClick=${() => setOpen(open === g ? "" : g)}>${open === g ? "Show fewer" : "Show all"}</button>`}</div>
        ${(open === g ? list : list.slice(0, 6)).map(r => html`<div class="row" style="padding:5px 0;border-bottom:1px solid var(--line-2);flex-wrap:nowrap;align-items:flex-start">
          <span class="grow">${r.text}<span class="faint small"> from ${r.by}, ${when(r.at)}</span></span>
          <button class="btn sm quiet" onClick=${() => confirm("Forget this rule? The agents may repeat the mistake it prevents.") && act(() => api(`/rules/${r.id}`, { method: "DELETE" }), "Forgot the rule")}>Forget</button></div>`)}</div>`)}</div>`; }}<//></section>`;
}

function Questions() {
  const state = useData(() => api("/competency-questions"), []);
  const [results, setResults] = useState(null), [adding, setAdding] = useState(false), [text, setText] = useState(""), [sparql, setSparql] = useState("");
  const run = async () => { const r = await act(() => api("/competency-questions/run", { method: "POST" })); if (r) setResults(Object.fromEntries(r.map(x => [x.id, x]))); };
  const add = async () => { const r = await act(() => api("/competency-questions", { method: "POST", body: { text, sparql } }), "Added the question"); if (r) { setAdding(false); setText(""); setSparql(""); } };
  return html`<section class="panel"><header><h2 class="grow">Questions the ontology should answer</h2>
      <button class="btn sm" onClick=${() => setAdding(!adding)}>Add question</button><button class="btn sm" onClick=${run}>Run all</button></header>
    <div class="body stack">
      ${adding && html`<div class="editor" style="margin:0"><label>Question<input class="field" value=${text} placeholder="Which accounts are on the Summit plan?" onInput=${e => setText(e.target.value)}/></label>
        <label>SPARQL that answers it<textarea class="field" style="font-family:ui-monospace,monospace;font-size:13px" value=${sparql} onInput=${e => setSparql(e.target.value)}></textarea></label>
        <div class="row"><button class="btn primary sm" disabled=${!text.trim() || !sparql.trim()} onClick=${add}>Save question</button></div></div>`}
      <${Loading} state=${state}>${qs => qs.length ? qs.map(q => { const r = results && results[q.id]; return html`<div style="padding:5px 0;border-bottom:1px solid var(--line-2)"><b>${q.text}</b>
          ${r && html`<div class="small ${r.runs ? "dim" : "err"}">${r.runs ? (r.answers.length ? `${plural(r.answers.length, "answer")}: ${r.answers.slice(0, 6).join("; ")}${r.answers.length > 6 ? " and more" : ""}` : "No answer in the current data") : "Does not run: " + r.error}</div>`}</div>`; })
        : html`<div class="empty" style="padding:4px 0"><b>No questions yet</b>Write down what people need to ask of this knowledge, with a query. Running them after each change shows whether the ontology still serves its purpose.</div>`}<//>
    </div></section>`;
}

export function GuidanceView() {
  return html`<div>
    <div class="page-head"><div><h1>Guidance</h1><p class="lede">How you steer the agents beyond fixing single items: ask for edits in plain words, see and prune what they learned from your corrections, and keep the questions the ontology must answer.</p></div></div>
    <div class="stack" style="max-width:900px;gap:18px"><${Curator}/><${Rules}/><${Questions}/></div></div>`;
}
