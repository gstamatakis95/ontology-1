// Quality: how much has been checked, how right the agents turn out to be when someone does check, where the
// gaps are, and who is doing the work. And the glossary: every term with its meaning, editable in place.
import { html, useState, api, act, reviewer, useData, Loading, Status, Lock, Editable, Aliases, STATUSES, STATUS_LABEL, href, go, plural } from "./ui.js";
import { useTeam, Avatar, Marks, ExportMenu } from "./team.js";

const pct = (a, b) => b ? Math.round(100 * a / b) : 0;

function Tile({ value, label, sub, to, tone }) {
  return html`<a class="tile ${tone || ""}" href=${to || null}><b class="num">${value}</b><span>${label}</span>${sub && html`<small>${sub}</small>`}</a>`;
}

function StatusBar({ counts, to }) {
  const total = STATUSES.reduce((a, s) => a + (counts[s] || 0), 0);
  if (!total) return html`<div class="bar empty"></div>`;
  return html`<div class="bar" role="img" aria-label=${STATUSES.map(s => `${counts[s] || 0} ${STATUS_LABEL[s].toLowerCase()}`).join(", ")}>
    ${STATUSES.map(s => counts[s] ? html`<a class=${s} style="flex:${counts[s]}" href=${to ? to(s) : null} title="${counts[s]} ${STATUS_LABEL[s].toLowerCase()} (${pct(counts[s], total)}%)"></a>` : null)}</div>`;
}

function Coverage({ classes }) {
  const [all, setAll] = useState(false);
  const rows = all ? classes : classes.slice(0, 10);
  const sum = c => STATUSES.reduce((a, s) => a + (c[s] || 0), 0), looked = c => sum(c) - (c.UNREVIEWED || 0);
  return html`<section class="panel"><header><h2 class="grow">Review coverage by class</h2><div class="legend" style="margin:0">${STATUSES.map(s => html`<${Status} status=${s}/>`)}</div></header>
    <table class="list cov"><thead><tr><th>Class</th><th>Owner</th><th style="width:27%">Entities</th><th class="r">Checked</th><th style="width:27%">Facts about them</th><th class="r">Checked</th></tr></thead><tbody>
      ${rows.map(c => html`<tr><td><a class="name" href=${href("ontology", c.id)}>${c.label}</a></td>
        <td>${c.owner ? html`<span class="person"><${Avatar} name=${c.owner} size=${18}/>${c.owner}</span>` : html`<span class="faint">nobody</span>`}</td>
        <td><${StatusBar} counts=${c.entities} to=${s => href("entities", null, { class_id: c.id, review: s })}/></td><td class="r num">${looked(c.entities)} of ${sum(c.entities)}</td>
        <td><${StatusBar} counts=${c.facts} to=${s => href("facts", null, { class_id: c.id, review: s })}/></td><td class="r num">${looked(c.facts)} of ${sum(c.facts)}</td></tr>`)}</tbody></table>
    ${classes.length > 10 && html`<div class="body"><button class="link small" onClick=${() => setAll(!all)}>${all ? "Show the ten largest" : `Show all ${classes.length} classes`}</button></div>`}</section>`;
}

function Bands({ bands, headline }) {
  const max = Math.max(1, ...bands.map(b => b.total));
  return html`<section class="panel"><header><h2>How right the agents are, by how sure they were</h2></header><div class="body">
    <p class="help" style="margin-bottom:10px">Each row is a band of agent confidence. The bar shows how many facts fall in it; the last column is what people found when they checked: the share they confirmed rather than rejected or corrected.
      A well-calibrated system keeps about 90% of what it scored 0.9.</p>
    <div class="bands">${bands.filter(b => b.total).map(b => { const checked = b.kept + b.wrong;
      return html`<span class="num dim">${b.lo.toFixed(1)} to ${b.hi.toFixed(1)}</span>
        <div class="bar" style="width:${Math.max(2, 100 * b.total / max)}%" role="img" aria-label="${b.total} facts: ${b.kept} confirmed, ${b.wrong} wrong, ${b.unreviewed} unchecked">
          ${b.kept ? html`<i class="ACCEPTED" style="flex:${b.kept}" title="${b.kept} confirmed"></i>` : null}${b.wrong ? html`<i class="REJECTED" style="flex:${b.wrong}" title="${b.wrong} rejected or corrected"></i>` : null}
          ${b.unreviewed ? html`<i class="UNREVIEWED" style="flex:${b.unreviewed}" title="${b.unreviewed} not checked"></i>` : null}</div>
        <span class="num">${b.total}</span><span class="num ${checked ? "" : "faint"}">${checked ? `${pct(b.kept, checked)}% of ${checked} kept` : "none checked"}</span>`; })}</div>
    <div class="legend"><span class="st ACCEPTED"><i class="sw ACCEPTED"></i>Confirmed by a person</span><span class="st REJECTED"><i class="sw REJECTED"></i>Rejected or corrected</span><span class="st UNREVIEWED"><i class="sw UNREVIEWED"></i>Not checked yet</span></div>
    ${!headline.checked && html`<p class="help" style="margin-top:8px">Nobody has checked a fact yet, so there is no measured precision. Accept or reject a few dozen from the review queue and this fills in.</p>`}
  </div></section>`;
}

function Throughput({ t }) {
  const totals = t.days.map(d => Object.values(t.counts[d] || {}).reduce((a, b) => a + b, 0)), max = Math.max(1, ...totals), sum = totals.reduce((a, b) => a + b, 0);
  const per = t.people.map(p => [p, t.days.reduce((a, d) => a + ((t.counts[d] || {})[p] || 0), 0)]);
  const day = d => new Date(d + "T00:00:00").toLocaleDateString([], { day: "numeric", month: "short" });
  return html`<section class="panel"><header><h2 class="grow">Corrections by people, last 14 days</h2><span class="dim num">${sum.toLocaleString()} in total</span></header><div class="body">
    <div class="cols14" role="img" aria-label="Corrections per day: ${t.days.map((d, i) => `${day(d)} ${totals[i]}`).join(", ")}">${t.days.map((d, i) => html`<div title="${day(d)}: ${totals[i]} ${totals[i] === 1 ? "change" : "changes"}${Object.entries(t.counts[d] || {}).map(([p, n]) => `\n${p}: ${n}`).join("")}">
      <span class="num">${totals[i] || ""}</span><i style="height:${totals[i] ? Math.max(3, 96 * totals[i] / max) : 0}px"></i><small>${i % 2 === 1 || i === 13 ? day(d) : ""}</small></div>`)}</div>
    ${per.length ? html`<div class="row" style="margin-top:12px;gap:14px">${per.map(([p, n]) => html`<a class="person" href=${href("team", null, { tab: "activity", member: p })}><${Avatar} name=${p} size=${18}/>${p} <b class="num">${n}</b></a>`)}</div>`
      : html`<p class="help">No one has corrected anything in the last two weeks.</p>`}
  </div></section>`;
}

function Gaps({ gaps }) {
  const [open, setOpen] = useState("");
  const link = (g, x) => g.key.startsWith("entity") ? href("entities", x.id) : g.key.startsWith("source") ? href("sources", x.id) : href("ontology", x.id);
  return html`<section class="panel"><header><h2>Gaps worth closing</h2></header><div class="body" style="padding-top:4px">
    ${gaps.map(g => html`<div class="gap"><button onClick=${() => setOpen(open === g.key ? "" : g.key)} aria-expanded=${open === g.key} disabled=${!g.items.length}><b class="num ${g.n ? "" : "faint"}">${g.n}</b><span class="grow">${g.label}</span>
        ${g.n === 0 ? html`<span class="st ACCEPTED small">none</span>` : g.items.length ? html`<span class="faint small">${open === g.key ? "hide" : "show"}</span>` : null}</button>
      ${g.n > 0 && !g.items.length && html`<a class="link small" href=${g.to}>See them</a>`}
      ${open === g.key && html`<div class="row" style="gap:5px;padding:0 0 10px 52px">${g.items.map(x => html`<a class="tag class" href=${link(g, x)}>${x.label}</a>`)}${g.n > g.items.length && html`<a class="link small" href=${g.to}>and ${g.n - g.items.length} more</a>`}</div>`}</div>`)}
  </div></section>`;
}

export function QualityView() {
  const state = useData(() => api("/ui/team/quality"), []);
  return html`<div>
    <div class="page-head"><div><h1>Quality</h1><p class="lede">How far the team has got and how much to trust what has not been checked yet. Every number links to the rows behind it.</p></div></div>
    <${Loading} state=${state}>${q => { const h = q.headline;
      return html`<div class="stack" style="gap:18px">
        <div class="tiles">
          <${Tile} value=${pct(h.facts_looked_at, h.facts) + "%"} label="of facts checked by a person" sub=${`${h.facts_looked_at.toLocaleString()} of ${h.facts.toLocaleString()}`} to=${href("facts", null, { review: "UNREVIEWED", sort: "confidence" })}/>
          <${Tile} value=${h.precision == null ? "n/a" : Math.round(h.precision * 100) + "%"} label="of checked agent facts were right" sub=${h.checked ? `measured on ${plural(h.checked, "checked fact")}` : "nothing checked yet"} to=${href("facts", null, { review: "REJECTED" })}/>
          <${Tile} value=${pct(h.entities_looked_at, h.entities) + "%"} label="of entities checked" sub=${`${h.entities_looked_at} of ${h.entities}`} to=${href("entities", null, { review: "UNREVIEWED", sort: "facts" })}/>
          <${Tile} value=${`${h.definitions[0]}/${h.definitions[1]}`} label="terms have a definition" to=${href("glossary", null, { missing: "1" })}/>
          <${Tile} value=${`${h.owned[0]}/${h.owned[1]}`} label="classes have an owner" to=${href("team")}/>
          <${Tile} value=${h.conflicts} label="conflicts to settle" tone=${h.conflicts ? "warn" : ""} to=${href("review", null, { tab: "conflicts" })}/>
          <${Tile} value=${h.open_discussions} label="open discussions" to=${href("discussions")}/>
          <${Tile} value=${h.open_proposals} label="open proposals" to=${href("proposals", null, { status: "open" })}/>
        </div>
        <${Coverage} classes=${q.classes}/>
        <div class="grid2"><${Bands} bands=${q.bands} headline=${h}/><${Throughput} t=${q.throughput}/></div>
        <div class="grid2"><section class="panel"><header><h2>Properties the agents get wrong most</h2></header>
          ${q.properties.some(p => p.precision != null) ? html`<table class="list"><thead><tr><th>Property</th><th class="r">Confirmed</th><th class="r">Wrong</th><th class="r">Right when checked</th><th class="r">Unchecked</th></tr></thead><tbody>
            ${q.properties.filter(p => p.precision != null).map(p => html`<tr><td><a class="name" href=${href("facts", null, { property_id: p.id })}>${p.label}</a></td><td class="r num">${p.kept}</td><td class="r num">${p.wrong}</td>
              <td class="r num"><b>${Math.round(p.precision * 100)}%</b></td><td class="r num dim">${p.unreviewed}</td></tr>`)}</tbody></table>`
            : html`<div class="empty"><b>Not enough reviews yet</b>Once people accept and reject facts, this lists the properties where the agents are least reliable, so you know where to look first and which definitions to sharpen.</div>`}</section>
          <${Gaps} gaps=${q.gaps}/></div>
      </div>`; }}<//>
  </div>`;
}

export function GlossaryView({ query }) {
  const t = useTeam();
  const state = useData(() => api("/ui/team/glossary"), []);
  const q = (query.q || "").toLowerCase(), kind = query.kind || "", missing = query.missing === "1";
  const [text, setText] = useState(query.q || "");
  const set = patch => go("glossary", null, { q: query.q || "", kind, missing: missing ? "1" : "", ...patch });
  const ops = (list, done) => act(() => api("/ontology/ops", { method: "POST", body: { ops: list, reviewer: reviewer() } }).then(r => { if (r.failed && r.failed.length) throw new Error(r.failed[0].error); return r; }), done);
  const steward = !t.me || t.me.can.steward;
  return html`<div>
    <div class="page-head"><div><h1>Glossary</h1><p class="lede">Every class and property with what it means, in words anyone on the team can read. ${steward ? "Click a definition to rewrite it." : "Propose a better definition if one is unclear."}</p></div>
      <span class="grow"></span><${ExportMenu} what="glossary" formats=${["md", "csv", "jsonl"]} label="Export glossary"/></div>
    <${Loading} state=${state}>${all => { const rows = all.filter(x => (!kind || x.kind === kind) && (!missing || !x.definition) && (!q || x.label.toLowerCase().includes(q) || x.definition.toLowerCase().includes(q) || x.aliases.some(a => a.toLowerCase().includes(q))));
      const letters = [...new Set(rows.map(x => x.label[0].toUpperCase()))];
      return html`<div>
        <div class="toolbar"><input class="field" style="width:240px" placeholder="Find a term or a word in a definition" value=${text} onInput=${e => { setText(e.target.value); set({ q: e.target.value }); }}/>
          <div class="seg">${[["", "All"], ["class", "Classes"], ["property", "Properties"]].map(([k, l]) => html`<button aria-pressed=${kind === k} onClick=${() => set({ kind: k })}>${l}<span class="n">${all.filter(x => !k || x.kind === k).length}</span></button>`)}</div>
          <label class="row" style="gap:5px"><input type="checkbox" checked=${missing} onChange=${e => set({ missing: e.target.checked ? "1" : "" })}/>Without a definition <span class="dim num">${all.filter(x => !x.definition).length}</span></label>
          <span class="grow"></span><span class="letters">${letters.map(l => html`<a href="#" onClick=${e => { e.preventDefault(); const el = document.getElementById("gl-" + l); el && el.scrollIntoView({ block: "start", behavior: "smooth" }); }}>${l}</a>`)}</span></div>
        ${!rows.length ? html`<div class="panel empty"><b>No term matches</b>${missing ? "Every term shown by these filters has a definition." : "Try another word, or clear the filters."}</div>` : html`<div class="gloss">
          ${rows.map((x, i) => { const first = i === 0 || rows[i - 1].label[0].toUpperCase() !== x.label[0].toUpperCase();
            return html`${first && html`<h2 id=${"gl-" + x.label[0].toUpperCase()}>${x.label[0].toUpperCase()}</h2>`}<article key=${x.id}>
              <div><a class="name term" href=${href("ontology", x.id)}>${x.label}</a> <${Lock} on=${x.locked}/>
                <div class="dim small">${x.kind}, ${x.context}</div>
                <div class="row" style="gap:6px;margin-top:6px"><${Status} status=${x.review} label=${false}/>${x.owner && html`<${Avatar} name=${x.owner} size=${18} title="Owned by ${x.owner}"/>`}
                  <${Marks} kind=${x.kind} id=${x.id} label=${x.label}/><span class="faint small">${x.uses} ${x.kind === "class" ? (x.uses === 1 ? "entity" : "entities") : (x.uses === 1 ? "fact" : "facts")}</span></div></div>
              <div><div class="def">${steward ? html`<${Editable} value=${x.definition} multiline placeholder="No definition yet. Click to write one sentence saying what this means." onSave=${v => ops([{ op: "set_definition", target: x.id, definition: v }], `Saved the definition of “${x.label}”`)}/>`
                  : x.definition || html`<span class="faint">No definition yet.</span>`}</div>
                ${steward ? html`<div style="margin-top:6px"><${Aliases} list=${x.aliases} onAdd=${a => ops([{ op: "add_alias", target: x.id, alias: a }], `Added “${a}”`)} onRemove=${a => ops([{ op: "remove_alias", target: x.id, alias: a }], `Removed “${a}”`)}/></div>`
                  : x.aliases.length > 0 && html`<div class="dim small" style="margin-top:4px">Also called ${x.aliases.join(", ")}</div>`}
                ${x.examples.length > 0 && html`<div class="faint small" style="margin-top:5px">For example ${x.examples.slice(0, 4).join(", ")}</div>`}
                ${!steward && html`<a class="link small" href=${href("proposals", "new", { target: x.id, action: "set_definition" })}>Propose a better definition</a>`}</div></article>`; })}</div>`}
      </div>`; }}<//>
  </div>`;
}
