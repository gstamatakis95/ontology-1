// Shell: navigation, global search, routing, toasts.
import { html, render, useState, useEffect, useRef, useCallback, api, useData, useRoute, useOutside, bus, href, go, reviewer, setReviewer, setToken, plural, Glyph } from "./ui.js";
import { OverviewView } from "./overview.js";
import { OntologyView } from "./ontology.js";
import { EntitiesView, EntityView } from "./entities.js";
import { FactsView, Triple } from "./facts.js";
import { Loading } from "./ui.js";
import { SourcesView, DocumentView, SourceDrawer } from "./sources.js";
import { ReviewView } from "./review.js";
import { HistoryView } from "./history.js";
import { GuidanceView } from "./guidance.js";
import { InboxView, DiscussionsView, TeamView } from "./work.js";
import { ProposalsView } from "./proposals.js";
import { QualityView, GlossaryView } from "./quality.js";
import { LearningView } from "./learn.js";
import { loadTeam, useTeam, usePulse, Identity, Presence, Bell, ConflictDialog, TalkDrawer, Discussion, AssignControl } from "./team.js";
import { FactBody } from "./facts.js";
import { GraphView } from "./graph.js";
import { TimeBar, TimeBanner, TimeView } from "./temporal.js";
import { AlertsView, AlertCount, WatchButton } from "./alerts.js";
import { AskView } from "./ask.js";
import { DropLayer, UploadTray, restoreUploads } from "./uploads.js";
import { StandardsView } from "./align.js";
import { TimelineView } from "./timeline.js";

const NAV = [["overview", "Overview"], ["ask", "Ask"], ["ontology", "Ontology"], ["standards", "Standards"], ["glossary", "Glossary"], ["entities", "Entities"], ["graph", "Graph"], ["timeline", "Timeline"], ["facts", "Facts"], ["sources", "Sources"], null,
  ["inbox", "Inbox"], ["review", "Review"], ["proposals", "Proposals"], ["discussions", "Discussions"], null, ["quality", "Quality"], ["learning", "Learning"], ["time", "Time"], ["history", "History"], ["team", "Team"], ["guidance", "Guidance"]];
const SECTION = { classes: ["Classes", x => href("ontology", x.id)], properties: ["Properties", x => href("ontology", x.id)], entities: ["Entities", x => href("entities", x.id)], documents: ["Sources", null], facts: ["Facts", null] };
NAV.splice(NAV.findIndex(n => n && n[0] === "inbox") + 1, 0, ["alerts", "Alerts"]);   // change alerts sit next to the inbox

function Search() {
  const [q, setQ] = useState(""), [res, setRes] = useState(null), [cur, setCur] = useState(0);
  const ref = useRef(), input = useRef(), timer = useRef();
  useOutside(ref, useCallback(() => setRes(null), []));
  useEffect(() => { const k = e => { if (e.key === "/" && !e.target.closest("input, textarea, select")) { e.preventDefault(); input.current.focus(); } };
    document.addEventListener("keydown", k); return () => document.removeEventListener("keydown", k); }, []);
  const type = v => { setQ(v); clearTimeout(timer.current); if (!v.trim()) return setRes(null);
    timer.current = setTimeout(() => api("/ui/search", { params: { q: v } }).then(r => { setRes(r); setCur(0); }, () => {}), 140); };
  const flat = [];
  if (res) for (const k of ["classes", "properties", "entities", "facts", "documents"]) res[k].forEach(x => flat.push({ k, x,
    to: k === "facts" ? (x.subject ? href("entities", x.subject.id) : href("facts", null, { q })) : k === "documents" ? href("sources", x.id, { find: q }) : SECTION[k][1](x) }));
  const pick = to => { setRes(null); setQ(""); input.current.blur(); location.hash = to; };
  const keys = e => { if (!res) return; if (e.key === "ArrowDown") { e.preventDefault(); setCur(c => Math.min(flat.length - 1, c + 1)); } else if (e.key === "ArrowUp") { e.preventDefault(); setCur(c => Math.max(0, c - 1)); }
    else if (e.key === "Enter" && flat[cur]) pick(flat[cur].to); else if (e.key === "Escape") { setRes(null); input.current.blur(); } };
  let i = -1, last = "";
  return html`<div class="search" ref=${ref} role="search">
    <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><circle cx="6" cy="6" r="4.3" fill="none" stroke="currentColor" stroke-width="1.6"/><path d="M9.3 9.3L13 13" stroke="currentColor" stroke-width="1.6"/></svg>
    <input ref=${input} value=${q} placeholder="Search classes, entities, facts and source text" aria-label="Search everything" onInput=${e => type(e.target.value)} onKeyDown=${keys} onFocus=${() => q && type(q)}/>
    ${!q && html`<kbd>/</kbd>`}
    ${res && html`<div class="results">${flat.length ? flat.map(r => { i++; const head = r.k !== last ? (last = r.k, html`<h3>${SECTION[r.k][0]}</h3>`) : null; const n = i;
      return html`${head}<a href=${r.to} aria-selected=${n === cur} onMouseEnter=${() => setCur(n)} onClick=${e => { e.preventDefault(); pick(r.to); }}>
        ${r.k === "facts" ? html`<${Triple} f=${r.x} link=${false}/>` : r.k === "documents" ? html`<b>${r.x.title}</b><span class="hint">${r.x.snippet ? "…" + r.x.snippet + "…" : ""}</span>`
          : html`<b>${r.x.label}</b><span class="hint">${r.x.hint}</span>`}</a>`; })
      : html`<div class="empty" style="padding:10px"><b>Nothing matches “${q}”</b>Search looks at names, aliases, values and the text of every source.</div>`}</div>`}
  </div>`;
}

function Toasts() {
  const [list, setList] = useState([]);
  useEffect(() => bus.on("toast", t => { if (!t.text) return; setList(l => [...l.slice(-2), t]); setTimeout(() => setList(l => l.filter(x => x.id !== t.id)), t.bad ? 7000 : 3800); }), []);
  return html`<div class="toasts" role="status" aria-live="polite">${list.map(t => html`<div class="toast ${t.bad ? "bad" : ""}" key=${t.id}>${t.text}</div>`)}</div>`;
}

// One fact on its own page: where a notification or a discussion about a fact lands.
function ItemView({ id, graph }) {
  const state = useData(() => api(`/ui/facts/${id}`), [id]);
  return html`<${Loading} state=${state}>${f => html`<div style="max-width:820px">
    <div class="crumbs" style="margin-bottom:8px"><a href=${href("facts")}>Facts</a><i>›</i>${f.subject && html`<a href=${href("entities", f.subject.id)}>${f.subject.name}</a>`}<span class="grow"></span><${WatchButton} kind="fact" id=${id} label="this fact" sm=${true}/></div>
    <div class="panel" style="padding:14px 16px"><${FactBody} f=${f} properties=${graph.properties} quotes=${4}/></div>
    <h3 style="margin:18px 0 6px">Assigned to</h3><${AssignControl} kind="fact" id=${id}/>
    <h3 style="margin:18px 0 8px">Discussion</h3><${Discussion} kind="fact" id=${id} key=${id}/></div>`}<//>`;
}

function App() {
  const route = useRoute();
  const team = useTeam();
  useEffect(() => { loadTeam(); restoreUploads(); }, []);
  usePulse(location.hash.split("?")[0] || "#/overview");
  const graph = useData(() => api("/ui/graph"), []);
  const summary = useData(() => api("/ui/summary"), []);
    const [needToken, setNeedToken] = useState(false);
  useEffect(() => bus.on("auth", () => setNeedToken(true)), []);
  useEffect(() => { window.scrollTo(0, 0); }, [route.view, route.id]);
  const g = graph.data, s = summary.data;
  const open = s ? Object.values(s.open_items).reduce((a, b) => a + b, 0) + s.changesets_to_review.length : 0;
  const titles = Object.fromEntries(NAV.filter(Boolean));
  useEffect(() => { document.title = `${titles[route.view] || "Overview"} · Ontology workbench`; }, [route.view]);
  let view;
  if (needToken) view = html`<div class="panel empty"><b>This service needs an access token</b>Paste the API token your administrator set for this deployment. It is kept for this browser tab only.
    <form class="row" style="margin-top:10px" onSubmit=${e => { e.preventDefault(); setToken(e.target.elements.t.value); setNeedToken(false); graph.reload(); summary.reload(); bus.emit("changed"); }}>
      <input class="field" name="t" type="password" aria-label="API token"/><button class="btn primary">Use this token</button></form></div>`;
  else if (!g) view = graph.error ? html`<div class="panel empty err"><b>Could not reach the service</b>${graph.error.message}</div>` : html`<div class="empty">Loading</div>`;
  else if (route.view === "ontology") view = html`<${OntologyView} id=${route.id} query=${route.query} graph=${g}/>`;
  else if (route.view === "entities") view = route.id ? html`<${EntityView} id=${route.id} graph=${g} key=${route.id}/>` : html`<${EntitiesView} query=${route.query} graph=${g}/>`;
  else if (route.view === "graph") view = html`<${GraphView} query=${route.query} graph=${g}/>`;
  else if (route.view === "facts") view = html`<${FactsView} query=${route.query} graph=${g}/>`;
  else if (route.view === "sources") view = route.id ? html`<${DocumentView} id=${route.id} query=${route.query} graph=${g} key=${route.id}/>` : html`<${SourcesView} query=${route.query}/>`;
  else if (route.view === "review") view = html`<${ReviewView} id=${route.id} query=${route.query} graph=${g}/>`;
  else if (route.view === "history") view = html`<${HistoryView} id=${route.id} query=${route.query} graph=${g}/>`;
  else if (route.view === "guidance") view = html`<${GuidanceView}/>`;
  else if (route.view === "inbox") view = html`<${InboxView}/>`;
  else if (route.view === "alerts") view = html`<${AlertsView} id=${route.id} query=${route.query}/>`;
  else if (route.view === "discussions") view = html`<${DiscussionsView} query=${route.query}/>`;
  else if (route.view === "team") view = html`<${TeamView} query=${route.query}/>`;
  else if (route.view === "proposals") view = html`<${ProposalsView} id=${route.id} query=${route.query} graph=${g} key=${route.id === "new" ? "new" : "list"}/>`;
  else if (route.view === "quality") view = html`<${QualityView}/>`;
  else if (route.view === "ask") view = html`<${AskView} query=${route.query}/>`;
  else if (route.view === "timeline") view = html`<${TimelineView} id=${route.id} query=${route.query} graph=${g} key=${route.id || "all"}/>`;
  else if (route.view === "learning") view = html`<${LearningView}/>`;
  else if (route.view === "time") view = html`<${TimeView} query=${route.query}/>`;
  else if (route.view === "standards") view = html`<${StandardsView} id=${route.id} query=${route.query} graph=${g}/>`;
  else if (route.view === "glossary") view = html`<${GlossaryView} query=${route.query}/>`;
  else if (route.view === "item" && route.id) view = html`<${ItemView} id=${location.hash.split("/")[3].split("?")[0]} graph=${g}/>`;
  else view = html`<${OverviewView}/>`;
  return html`<div class="shell">
    <aside class="rail">
      <a class="brand" href="#/overview"><svg width="20" height="20" viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="8" fill="none" stroke="#fff" stroke-width="2"/><path d="M10 2a8 8 0 0 1 0 16z" fill="#fff"/></svg><span>Ontology workbench</span></a>
      <nav aria-label="Sections">${NAV.map(n => n ? html`<a href=${href(n[0])} aria-current=${route.view === n[0] ? "page" : null}>${n[1]}${n[0] === "review" && open > 0 ? html`<span class="count">${open}</span>` : n[0] === "inbox" && team.unread > 0 ? html`<span class="count pill">${team.unread}</span>` : n[0] === "alerts" ? html`<${AlertCount}/>` : null}</a>` : html`<hr/>`)}</nav>
      <div class="foot"><${Identity}/>
        <span>${team.me && team.me.member ? "Every change you make is recorded under your name." : "Your name is recorded with every change you make."}</span><a href="/docs" target="_blank" rel="noopener" style="text-decoration:underline">API reference</a></div>
    </aside>
    <div class="main">
      <div class="topbar"><${Search}/><span class="grow"></span><${TimeBar}/><${Presence}/><${Bell}/>${g && html`<a class="version" href=${href("history")} title="Ontology version">version ${g.version}</a>`}</div>
      <${TimeBanner}/>
      <main class="page">${view}</main>
    </div>
    ${g && html`<${SourceDrawer} graph=${g}/>`}
    <${TalkDrawer}/><${ConflictDialog}/>
    <${UploadTray}/><${DropLayer}/>
    <${Toasts}/>
  </div>`;
}

const root = document.getElementById("root");
root.textContent = "";
render(html`<${App}/>`, root);
