// Overview: what exists, how much of it a person has looked at, and what to do next.
import { html, useState, api, act, useData, Loading, Status, Glyph, STATUSES, STATUS_LABEL, href, plural, when, toast, bus } from "./ui.js";

function Progress({ label, counts, to }) {
  const total = STATUSES.reduce((a, s) => a + (counts[s] || 0), 0) || 1;
  const done = (counts.REVIEWED || 0) + (counts.ACCEPTED || 0) + (counts.REJECTED || 0);
  return html`<a class="name" href=${to()}>${label}</a>
    <div class="bar" role="img" aria-label="${label}: ${STATUSES.map(s => `${counts[s] || 0} ${STATUS_LABEL[s].toLowerCase()}`).join(", ")}">
      ${STATUSES.map(s => counts[s] ? html`<a class=${s} style="flex:${counts[s]}" href=${to(s)} title="${counts[s]} ${STATUS_LABEL[s].toLowerCase()}"></a>` : null)}</div>
    <span class="num dim small">${Math.round(100 * done / total)}% looked at</span>`;
}

function Runs({ summary }) {
  const [busy, setBusy] = useState("");
  const run = async (kind, body, say) => { setBusy(kind); const r = await act(() => api(`/runs/${kind}`, { method: "POST", body: { wait: true, ...body } }).then(r => { if (r.status !== "done") throw new Error((r.error || "The run failed").split("\n")[0]); return r; }), say); setBusy(""); return r; };
  const validate = async () => { setBusy("validate"); const v = await act(() => api("/validate")); setBusy(""); if (v) toast(v.total ? `${plural(v.total, "problem")} found: ${Object.entries(v.counts).filter(([, n]) => n).map(([k, n]) => `${n} ${k.replace(/_/g, " ")}`).join(", ")}` : "Everything is consistent. No problems found.", !!v.total); };
  return html`<div class="stack"><div class="row">
      <button class="btn" disabled=${!!busy} onClick=${() => run("population", { only_new: true }, r => `Read the new sources: ${plural(r.stats.committed || 0, "fact")} recorded, ${r.stats.flagged || 0} flagged for a look`)}>${busy === "population" ? "Reading sources" : "Extract facts from new sources"}</button>
      <button class="btn" disabled=${!!busy} onClick=${() => run("discovery", {}, r => r.stats.changeset_id ? `Discovery made ${plural(r.stats.applied ?? r.stats.ops, "schema change")}. They are live; see Review.` : "Discovery found nothing new to add")}>${busy === "discovery" ? "Looking for new classes" : "Look for new classes and properties"}</button>
      <button class="btn" disabled=${!!busy} onClick=${validate}>${busy === "validate" ? "Checking" : "Check consistency"}</button></div>
    <p class="help">Runs use the “${summary.backend}” backend. Results are live as soon as a run finishes${summary.review_mode === "gated" ? " (this deployment holds low-confidence items for review first)" : ""}; whatever you have reviewed or locked is left alone.</p>
    ${summary.runs.length > 0 && html`<div class="small dim">Last run: ${({ discovery: "discovery", upload: "a file was added" }[summary.runs[0].kind] || "extraction")}, ${summary.runs[0].status}, ${when(summary.runs[0].finished_at || summary.runs[0].started_at)}</div>`}</div>`;
}

export function OverviewView() {
  const state = useData(() => api("/ui/summary"), []);
  return html`<${Loading} state=${state}>${s => { const c = s.counts, facts = (c.assertions.committed || 0) + (c.assertions.pending || 0);
    const r = s.review, open = Object.values(s.open_items).reduce((a, b) => a + b, 0);
    const empty = !c.documents;
    const unrev = (r.facts.UNREVIEWED || 0);
    return html`<div>
      <div class="ov">
        <div>
          ${empty ? html`<p class="statement">Nothing has been read yet. Drop files on this window to begin.</p>
            <p class="lede dim" style="margin-top:12px;max-width:60ch">PDF, Word, slides, Markdown, text, web pages and call transcripts are read and extracted as soon as they land. From the command line: <code>ontosvc ingest path/to/files</code>, or load the sample data with <code>ontosvc demo</code>. Then run the agents below.</p>`
          : html`<p class="statement"><a href=${href("facts")}>${plural(facts, "fact")}</a> about <a href=${href("entities")}>${plural(c.entities, "entity", "entities")}</a>, read from <a href=${href("sources")}>${plural(c.documents, "source")}</a>.</p>
            <p class="lede dim" style="margin-top:12px;max-width:62ch">All of it is available now, in the API and the exports. Ontology version ${s.ontology_version}. ${unrev ? `${plural(unrev, "fact")} ${unrev === 1 ? "has" : "have"} not been looked at by a person yet.` : "A person has looked at every fact."}</p>`}
          <h2 style="margin:30px 0 12px">How much has been reviewed</h2>
          <div class="progress">
            <${Progress} label="Facts" counts=${r.facts} to=${s => href("facts", null, s ? { review: s } : null)}/>
            <${Progress} label="Entities" counts=${r.entities} to=${s => href("entities", null, s ? { review: s } : null)}/>
            <${Progress} label="Classes" counts=${r.classes} to=${() => href("ontology")}/>
            <${Progress} label="Properties" counts=${r.properties} to=${() => href("ontology")}/>
          </div>
          <div class="legend">${STATUSES.map(st => html`<${Status} status=${st}/>`)}</div>
          <h2 style="margin:32px 0 10px">Run the agents</h2>
          <${Runs} summary=${s}/>
        </div>
        <div>
          <h2 style="margin-bottom:4px">Worth a look</h2>
          <div class="todo">
            ${open > 0 && html`<a href=${href("review")}><b>${open}</b><span>items the agents were unsure about<span class="dim small" style="display:block">${Object.entries(s.open_items).map(([k, n]) => `${n} ${({ assertion: "low confidence", audit: "spot checks", conflict: "conflicts", retype: "class in doubt", violation: "rule breaks", lock_conflict: "clashes with your edits" })[k] || k}`).join(", ")}</span></span></a>`}
            ${s.changesets_to_review.map(cs => html`<a href=${href("review", cs.id, { tab: "schema" })}><b>v${cs.version_after || "?"}</b><span>schema changes that nobody has confirmed<span class="dim small" style="display:block">${cs.rationale}, ${when(cs.created_at)}</span></span></a>`)}
            ${(r.entities.UNREVIEWED || 0) > 0 && html`<a href=${href("entities", null, { review: "UNREVIEWED", sort: "facts" })}><b>${r.entities.UNREVIEWED}</b><span>entities not yet reviewed<span class="dim small" style="display:block">start with the ones that carry the most facts</span></span></a>`}
            ${!open && !s.changesets_to_review.length && !(r.entities.UNREVIEWED) && html`<p class="help" style="padding:10px 0">Nothing is waiting. New sources will add to this list.</p>`}
          </div>
          <h2 style="margin:30px 0 4px">Recent changes by people</h2>
          ${s.recent.length ? html`<div class="feed">${s.recent.map(g => html`<div><time>${when(g.at)}</time><span><b>${g.author}</b> ${g.entries[0].text.charAt(0).toLowerCase() + g.entries[0].text.slice(1)}${g.count > 1 ? ` and ${g.count - 1} more` : ""}</span></div>`)}</div>
            <p style="margin-top:8px"><a class="link small" href=${href("history", null, { tab: "log", people: "1" })}>See the full log</a></p>`
            : html`<p class="help" style="padding:10px 0">No one has corrected anything yet. Accepts, edits, merges and rejects show up here.</p>`}
        </div>
      </div></div>`; }}<//>`;
}
