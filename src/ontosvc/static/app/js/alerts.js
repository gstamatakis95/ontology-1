// Change alerts: the alerts screen, the watch control, the count in the navigation and the strip on an entity page.
// This file brings its own stylesheet (alerts.css) so that nothing else has to know about it.
import { html, useState, useEffect, useRef, useCallback, api, act, bus, useData, useOutside, Loading, href, go, plural, when, toast, openSource, reviewer, EntityPicker } from "./ui.js";
import { useTeam, Avatar } from "./team.js";

if (!document.getElementById("alerts-css"))
  document.head.appendChild(Object.assign(document.createElement("link"), { id: "alerts-css", rel: "stylesheet", href: new URL("../alerts.css", import.meta.url).href }));

const BASE = "/ui/team/alerts";

// ---- words and marks ------------------------------------------------------------------------------------
const KIND = {
  contradiction: { one: "Contradiction", many: "Contradictions" },
  expiry: { one: "Ending", many: "Ending" },
  change: { one: "Change", many: "Changes" },
};
const EVENT = { retired: "No longer true", conflict: "Sources disagree", expired: "Ended", ended: "Ended", expiring: "Ends soon", replaced: "Changed", added: "New",
  removed: "Withdrawn", corrected: "Corrected", restored: "Current again", dated: "End date set", renamed: "Renamed", retyped: "Moved", merged: "Merged" };
const REASON = { denial: "A later source denies it.", replacement: "A later source says it was replaced.", single_valued: "A newer value took its place." };

export function KindIcon({ kind, size = 16 }) {
  const p = { width: size, height: size, viewBox: "0 0 16 16", "aria-hidden": "true", fill: "none", stroke: "currentColor", "stroke-width": 1.6, "stroke-linecap": "round", "stroke-linejoin": "round" };
  if (kind === "contradiction") return html`<svg ...${p}><path d="M2.5 5.5h8M8 3l2.5 2.5L8 8"/><path d="M13.5 10.5h-8M8 8l-2.5 2.5L8 13"/></svg>`;
  if (kind === "expiry") return html`<svg ...${p}><circle cx="8" cy="8.6" r="5.2"/><path d="M8 5.8v3l1.9 1.2M6.3 1.6h3.4"/></svg>`;
  return html`<svg ...${p}><path d="M8 2.5l5.2 10.5H2.8z"/></svg>`;
}
const Eye = ({ on }) => html`<svg width="15" height="15" viewBox="0 0 16 16" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round">
  <path d="M1.4 8S3.8 3.6 8 3.6 14.6 8 14.6 8 12.2 12.4 8 12.4 1.4 8 1.4 8z" fill=${on ? "currentColor" : "none"} fill-opacity=${on ? .16 : 0}/><circle cx="8" cy="8" r="2" fill=${on ? "currentColor" : "none"}/></svg>`;

const MONTH = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const day = iso => { if (!iso) return ""; const [y, m, d] = iso.slice(0, 10).split("-"); return `${+d} ${MONTH[+m - 1]} ${y}`; };
const who = () => ({ reviewer: reviewer() });

// ---- one small store: my open and unread alerts, polled ---------------------------------------------------
const store = { open: 0, unread: 0, known: null };
let pulling = false, soon;
function pull() {
  if (pulling || document.hidden) return;
  pulling = true;
  api(`${BASE}/count`).then(c => {
    const ids = c.latest.map(a => a.id);
    const fresh = store.known ? c.latest.filter(a => !store.known.has(a.id)) : [];
    store.known = new Set([...(store.known || []), ...ids]);
    const moved = store.open !== c.open || store.unread !== c.unread;
    store.open = c.open; store.unread = c.unread;
    if (fresh.length) { toast(fresh.length === 1 ? `New alert. ${fresh[0].title}` : `${fresh.length} new alerts. ${fresh[0].title}`); }
    if (moved || fresh.length) bus.emit("alerts");
  }, () => {}).finally(() => { pulling = false; });
}
bus.on("changed", () => { clearTimeout(soon); soon = setTimeout(pull, 900); });
bus.on("identity", () => { store.known = null; store.open = store.unread = 0; bus.emit("alerts"); setTimeout(pull, 200); });
let started = false;
function start() { if (started) return; started = true; pull(); setInterval(pull, 10000); document.addEventListener("visibilitychange", pull); }
export function useAlerts() {
  const [, tick] = useState(0);
  useEffect(() => { start(); return bus.on("alerts", () => tick(n => n + 1)); }, []);
  return store;
}
// The count next to "Alerts" in the navigation.
export function AlertCount() {
  const s = useAlerts();
  return s.unread > 0 ? html`<span class="count pill" title="${s.unread} unread">${s.unread}</span>` : s.open > 0 ? html`<span class="count">${s.open}</span>` : null;
}

// ---- the watch control --------------------------------------------------------------------------------------
const SCOPE = { all: "Every change", key: "Key details", custom: "Chosen details" };

function ScopeForm({ info, watch, onSave }) {
  const keys = info.properties.filter(p => p.key), picked = new Set(watch.properties || []);
  const set = (scope, properties) => onSave({ scope, properties: properties || [] });
  return html`<div class="watch-scope" role="radiogroup" aria-label="What to be told about">
    <label><input type="radio" name="scope" checked=${watch.scope === "all"} onChange=${() => set("all")}/><span><b>Every change</b><small>New, changed, ended and contradicted facts</small></span></label>
    <label><input type="radio" name="scope" checked=${watch.scope === "key"} onChange=${() => set("key")}/><span><b>Key details only</b>
      <small>${keys.length ? keys.slice(0, 4).map(p => p.label).join(", ") + (keys.length > 4 ? ` and ${keys.length - 4} more` : "") : "Properties that hold one value"}</small></span></label>
    <label><input type="radio" name="scope" checked=${watch.scope === "custom"} onChange=${() => set("custom", keys.map(p => p.id))}/><span><b>Only what I pick</b><small>Choose the details below</small></span></label>
    ${watch.scope === "custom" && html`<div class="watch-props">${info.properties.map(p => html`<label><input type="checkbox" checked=${picked.has(p.id)}
        onChange=${e => { e.target.checked ? picked.add(p.id) : picked.delete(p.id); set("custom", [...picked]); }}/>${p.label}${p.facts ? html`<span class="faint num">${p.facts}</span>` : null}</label>`)}</div>`}
  </div>`;
}

export function WatchButton({ kind, id, label, sm }) {
  const state = useData(() => api(`${BASE}/watching`, { params: { kind, id } }), [kind, id]);
  const [open, setOpen] = useState(false);
  const ref = useRef();
  useOutside(ref, useCallback(() => setOpen(false), []));
  const d = state.data;
  if (!d) return null;
  const w = d.watch, rich = kind === "entity" || kind === "class";
  const begin = async () => {
    const r = await act(() => api(`${BASE}/watches`, { method: "POST", body: { kind, id, scope: "all" } }), `Watching ${label || "this"}. You will be told when it changes.`);
    if (r && rich) setOpen(true);
  };
  const save = body => act(() => api(`${BASE}/watches/${w.id}`, { method: "PATCH", body }));
  const stop = () => { setOpen(false); act(() => api(`${BASE}/watches/${w.id}`, { method: "DELETE" }), `Stopped watching ${label || "this"}`); };
  return html`<span class="menu-wrap watch-wrap" ref=${ref}>
    <button class="btn ${sm ? "sm" : ""} watch ${w ? "on" : ""}" aria-pressed=${!!w} aria-expanded=${open} title=${w ? "You are told when this changes. Click to change what you hear about." : "Be told when this changes"}
      onClick=${() => w ? setOpen(o => !o) : begin()}><${Eye} on=${!!w}/>${w ? "Watching" : "Watch"}${w && rich && w.scope !== "all" ? html`<span class="n">${SCOPE[w.scope].toLowerCase()}</span>` : null}${d.others.length > 0 && !w ? html`<span class="n">${d.others.length}</span>` : null}</button>
    ${open && w && html`<div class="menu watch-pop" role="dialog" aria-label="Watch settings">
      <h4>Tell me about ${label || "this"}</h4>
      ${rich ? html`<${ScopeForm} info=${d} watch=${w} onSave=${save}/>` : html`<p class="help">You are told when this ${kind} changes, is contradicted or ends.</p>`}
      ${d.others.length > 0 && html`<div class="watch-others">${d.others.slice(0, 5).map(n => html`<${Avatar} name=${n} size=${20}/>`)}<span class="help">${d.others.length === 1 ? `${d.others[0]} also watches this` : `${d.others.length} others also watch this`}</span></div>`}
      <div class="row watch-foot"><a class="link small" href=${href("alerts")} onClick=${() => setOpen(false)}>My alerts</a><span class="grow"></span><button class="btn sm quiet danger" onClick=${stop}>Stop watching</button></div>
    </div>`}
  </span>`;
}

// ---- one alert ------------------------------------------------------------------------------------------
const Val = ({ c, cls }) => c ? html`<span class="val ${cls || ""}">${c.negated ? "not " : ""}${c.value}</span>` : null;
const Arrow = () => html`<span class="arrow" aria-label="became">→</span>`;

function Statement({ a }) {
  const p = a.payload, b = p.before, n = p.after, ev = a.event, ent = p.entity;
  if (!b) return html`<p class="say">${ent ? html`<a class="who" href=${href("entities", ent.id)} onClick=${e => e.stopPropagation()}>${ev === "renamed" ? p.now : ent.name}</a>` : null}
    <span class="prop">${ev === "renamed" ? "was called" : ev === "retyped" ? "moved from" : "was merged; it used to be"}</span>
    ${ev === "retyped" ? html`<span class="val was">${p.was}</span><${Arrow}/><span class="val now">${p.now}</span>` : html`<span class="val was">${p.was}</span>`}</p>`;
  const body = ev === "replaced" || ev === "corrected" ? html`<${Val} c=${b} cls="was"/><${Arrow}/><${Val} c=${n} cls="now"/>`
    : ev === "conflict" ? html`<${Val} c=${b}/><span class="arrow" aria-label="against">≠</span>${n && n.value !== b.value ? html`<${Val} c=${n}/>` : html`<span class="val">${n && n.negated ? "denied" : "said again"}</span>`}`
    : ev === "added" || ev === "restored" ? html`<${Val} c=${b} cls="now"/>`
    : ev === "expiring" || ev === "dated" ? html`<${Val} c=${b}/>`
    : html`<${Val} c=${b} cls="was"/>`;
  return html`<p class="say">${ent && html`<a class="who" href=${href("entities", ent.id)} onClick=${e => e.stopPropagation()}>${ent.name}</a>`}<span class="prop">${b.property}</span>${body}</p>`;
}

function Detail({ a }) {
  const p = a.payload, b = p.before, n = p.after, ev = a.event;
  if (!b) return p.by ? html`<p class="note">Changed by ${p.by}.</p>` : null;
  const held = b.valid_from ? `It held from ${day(b.valid_from)}${b.valid_to ? ` to ${day(b.valid_to)}` : ""}.` : b.valid_to ? `It held until ${day(b.valid_to)}.` : "";
  const text = ev === "retired" ? `${REASON[p.reason] || "A later source ended it."} ${held}`
    : ev === "conflict" ? `Nobody can tell which is right${p.note ? `: ${p.note}` : ""}. Both stay current until someone decides.`
    : ev === "expiring" ? `Its stated end is ${day(b.valid_to)}. After that day it is no longer shown as current.`
    : ev === "expired" ? `Its stated end, ${day(b.valid_to)}, has passed. It is kept in the history and no longer shown as current.`
    : ev === "ended" ? `A source says it ended on ${day(b.valid_to)}. ${b.valid_from ? `It had held since ${day(b.valid_from)}.` : ""}`
    : ev === "replaced" ? `The new value holds from ${day(n && n.valid_from)}. ${held}`
    : ev === "corrected" ? `${p.by || "Someone"} corrected it. The earlier value stays in the history.`
    : ev === "removed" ? (p.how === "rejected" ? `${p.by || "A reviewer"} rejected it.` : "Its source was deleted, so the fact was withdrawn with it.")
    : ev === "restored" ? "It was ended before and is current again."
    : ev === "dated" ? `${p.by || "Someone"} set its end to ${day(b.valid_to)}.`
    : ev === "added" ? (b.valid_from ? `It holds from ${day(b.valid_from)}.` : "") : "";
  return text.trim() ? html`<p class="note">${text}</p>` : null;
}

function Proof({ a }) {
  const p = a.payload, c = (p.after && p.after.quote) ? p.after : p.before;
  const q = c && c.quote;
  if (!q) return null;
  return html`<button class="quote" title="Read this in its source" onClick=${e => { e.stopPropagation(); openSource(q.doc_id, [q.start, q.end], c.id); }}>
    “${q.text}”<cite>${q.speaker ? q.speaker + ", " : ""}${q.doc_title}${q.doc_date ? ", " + day(q.doc_date) : ""}</cite></button>`;
}

// "It still holds": the answer to an ending alert that is wrong or out of date.
function Extend({ a, onClose }) {
  const [mode, setMode] = useState("open"), [until, setUntil] = useState("");
  const min = new Date(Date.now() + 864e5).toISOString().slice(0, 10);
  const save = () => act(() => api(`${BASE}/${a.id}/extend`, { method: "POST", body: { valid_to: mode === "open" ? null : until } }),
    mode === "open" ? "Kept as current, with no end date" : `Kept as current until ${day(until)}`).then(r => r && onClose());
  return html`<div class="extend" onClick=${e => e.stopPropagation()}>
    <label><input type="radio" name="ext-${a.id}" checked=${mode === "open"} onChange=${() => setMode("open")}/>It has no end date</label>
    <label><input type="radio" name="ext-${a.id}" checked=${mode === "until"} onChange=${() => setMode("until")}/>It holds until
      <input class="field" type="date" min=${min} value=${until} onFocus=${() => setMode("until")} onInput=${e => { setUntil(e.target.value); setMode("until"); }} aria-label="New end date"/></label>
    <span class="row"><button class="btn sm primary" disabled=${mode === "until" && !until} onClick=${save}>Keep it current</button><button class="btn sm quiet" onClick=${onClose}>Cancel</button></span>
  </div>`;
}

function AlertCard({ a, current, onSelect, canEdit }) {
  const [extending, setExtending] = useState(false);
  const ref = useRef();
  useEffect(() => { if (current && ref.current) ref.current.scrollIntoView({ block: "nearest", behavior: "smooth" }); }, [current]);
  const p = a.payload, ent = p.entity, done = a.state === "done";
  const read = () => !a.read && api(`${BASE}/read`, { method: "POST", body: { ids: [a.id] } }).then(() => bus.emit("changed"), () => {});
  const setState = (state, say) => act(() => api(`${BASE}/${a.id}/state`, { method: "POST", body: { state } }), say);
  const snooze = days => act(() => api(`${BASE}/${a.id}/snooze`, { method: "POST", body: { days } }), days ? `Hidden for ${plural(days, "day")}` : "Back in your alerts");
  const undo = () => act(async () => { await api(`/contradictions/${p.link_id}/undo`, { method: "POST", body: who() }); return api(`${BASE}/${a.id}/state`, { method: "POST", body: { state: "done" } }); },
    "The fact is current again and the agents will not end it a second time.");
  const ending = ["expired", "expiring", "ended"].includes(a.event);
  const watch = (a.why || []).find(w => w.type === "watch");
  return html`<article ref=${ref} class="alert k-${a.kind} ${a.read ? "" : "unread"} ${current ? "current" : ""} ${done ? "done" : ""}" data-alert=${a.id} tabindex="0"
      onClick=${() => { onSelect(); read(); }} onFocus=${onSelect}>
    <div class="mark"><${KindIcon} kind=${a.kind}/></div>
    <div class="body">
      <header><span class="ev">${EVENT[a.event] || a.event}</span>${a.event === "expiring" && html`<span class="due">${p.days <= 0 ? "today" : p.days === 1 ? "tomorrow" : `in ${p.days} days`}</span>`}
        ${(a.why || []).map(w => html`<span class="why ${w.type}" title="Why you got this">${w.text}</span>`)}<span class="grow"></span>
        <time title=${new Date(a.created_at).toLocaleString()}>${when(a.created_at)}</time>${!a.read && html`<i class="dot" title="Unread"></i>`}</header>
      <${Statement} a=${a}/>
      <${Detail} a=${a}/>
      <${Proof} a=${a}/>
      ${extending ? html`<${Extend} a=${a} onClose=${() => setExtending(false)}/>` : html`<footer onClick=${e => e.stopPropagation()}>
        ${a.event === "conflict" && html`<a class="btn sm primary" href=${href("review", null, { tab: "doubts", kind: "contradiction" })}>Decide which is right</a>`}
        ${a.event === "retired" && p.link_id && canEdit && !done && html`<button class="btn sm" onClick=${undo}>It is still true</button>`}
        ${ending && canEdit && !done && html`<button class="btn sm" onClick=${() => setExtending(true)}>It still holds</button>`}
        ${ent && html`<a class="btn sm" href=${href("entities", ent.id)}>Open ${ent.name}</a>`}
        ${a.fact_id && html`<a class="btn sm quiet" href="#/item/fact/${a.fact_id}">Discuss</a>`}
        <span class="grow"></span>
        ${a.snoozed ? html`<button class="btn sm quiet" onClick=${() => snooze(0)}>Wake up</button>`
          : !done && html`<button class="btn sm quiet" title="Hide until tomorrow (s)" onClick=${() => snooze(1)}>Snooze</button>`}
        ${done ? html`<button class="btn sm quiet" onClick=${() => setState("open", "Back in your alerts")}>Reopen</button>`
          : html`<button class="btn sm done-btn" title="Done (e)" onClick=${() => setState("done", "Done")}><svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d="M2 6.4l2.6 2.6L10 3.4" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>Done</button>`}
      </footer>`}
    </div>
  </article>`;
}

// ---- right column: what I watch, and what else I am told about --------------------------------------------
function Watching() {
  const state = useData(() => api(`${BASE}/watches`), []);
  const [adding, setAdding] = useState(0);
  const patch = (w, body) => act(() => api(`${BASE}/watches/${w.id}`, { method: "PATCH", body }));
  const add = e => act(() => api(`${BASE}/watches`, { method: "POST", body: { kind: "entity", id: e.id, scope: "all" } }), `Watching ${e.name}`).then(() => setAdding(n => n + 1));
  return html`<section class="watching"><h2>Watching</h2>
    <${Loading} state=${state}>${list => html`<div>
      ${list.length ? html`<ul class="watch-list">${list.map(w => html`<li>
          <${Eye} on=${true}/>
          <span class="grow"><a class="name" href=${w.link}>${w.label}</a><small>${w.target_kind === "entity" ? w.hint || "entity" : w.target_kind === "class" ? "every entity of this class" : w.target_kind}${w.alerts ? `, ${plural(w.alerts, "alert")} so far` : ""}</small></span>
          ${(w.target_kind === "entity" || w.target_kind === "class") && html`<select class="field scope" aria-label="What to be told about ${w.label}" value=${w.scope} onChange=${e => patch(w, { scope: e.target.value, properties: w.properties })}>
            <option value="all">Every change</option><option value="key">Key details</option>${w.scope === "custom" && html`<option value="custom">${plural(w.properties.length, "detail")}</option>`}</select>`}
          <button class="x" aria-label="Stop watching ${w.label}" title="Stop watching" onClick=${() => act(() => api(`${BASE}/watches/${w.id}`, { method: "DELETE" }), `Stopped watching ${w.label}`)}>×</button></li>`)}</ul>`
        : html`<p class="help">You are not watching anything yet. Watch a customer, a product or any other entity and you are told when a detail about it changes.</p>`}
      <div class="watch-add" key=${adding}><${EntityPicker} placeholder="Watch another entity" onPick=${add}/></div>
      <p class="help">Open a class, a property or a single fact to watch that instead.</p></div>`}<//>
  </section>`;
}

function Prefs() {
  const state = useData(() => api(`${BASE}/prefs`), []);
  const set = body => act(() => api(`${BASE}/prefs`, { method: "PUT", body }));
  return html`<section class="prefs"><h2>Also tell me</h2>
    <${Loading} state=${state}>${p => html`<div>
      <label><input type="checkbox" checked=${p.reviewed} onChange=${e => set({ reviewed: e.target.checked })}/><span>When a fact I confirmed or edited stops being true</span></label>
      <label><input type="checkbox" checked=${p.assigned} onChange=${e => set({ assigned: e.target.checked })}/><span>When something assigned to me changes</span></label>
      <label><input type="checkbox" checked=${p.owned} onChange=${e => set({ owned: e.target.checked })}/><span>About contradictions and end dates in the classes I own</span></label>
      <label class="soon"><span>Warn me before a fact ends</span><select class="field" value=${p.soon_days} onChange=${e => set({ soon_days: +e.target.value })} aria-label="Notice before a fact ends">
        <option value="0">On the day</option>${[3, 7, 14, 30, 60].map(n => html`<option value=${n}>${n} days ahead</option>`)}</select></label></div>`}<//>
  </section>`;
}

// ---- the screen -------------------------------------------------------------------------------------------
const bucket = iso => { const d = new Date(iso), n = new Date(), y = new Date(n.getTime() - 864e5);
  return d.toDateString() === n.toDateString() ? "Today" : d.toDateString() === y.toDateString() ? "Yesterday" : d.toLocaleDateString([], { weekday: "long", day: "numeric", month: "long" }); };

export function AlertsView({ id, query }) {
  const t = useTeam();
  const kind = query.kind || "", stateQ = id ? "all" : query.state || "open";
  const state = useData(() => api(BASE, { params: { kind, state: stateQ } }), [kind, stateQ, t.me && t.me.name]);
  const [cur, setCur] = useState(id || null);
  const [busy, setBusy] = useState(false);
  useEffect(() => bus.on("alerts", state.reload), [state.reload]);
  useEffect(() => { if (id) { setCur(id); api(`${BASE}/read`, { method: "POST", body: { ids: [id] } }).then(() => bus.emit("changed"), () => {}); } }, [id]);
  const set = patch => go("alerts", null, { kind, state: stateQ === "open" || id ? "" : stateQ, ...patch });
  const d = state.data, items = d ? d.items : [];
  const canEdit = !t.me || !t.me.member || t.me.can.curate;
  const live = useRef({});
  live.current = { items, cur };
  useEffect(() => {
    const key = e => {
      if (e.target.closest("input, textarea, select, .modal") || e.metaKey || e.ctrlKey || e.altKey) return;
      const { items, cur } = live.current, i = items.findIndex(a => a.id === cur), a = items[i];
      if (e.key === "j" || e.key === "k") { e.preventDefault(); const n = items[Math.max(0, Math.min(items.length - 1, i < 0 ? 0 : i + (e.key === "j" ? 1 : -1)))]; if (n) setCur(n.id); }
      else if (a && e.key === "e" && a.state !== "done") { const next = items[i + 1] || items[i - 1]; act(() => api(`${BASE}/${a.id}/state`, { method: "POST", body: { state: "done" } }), "Done"); setCur(next ? next.id : null); }
      else if (a && e.key === "s" && a.state !== "done") { const next = items[i + 1] || items[i - 1]; act(() => api(`${BASE}/${a.id}/snooze`, { method: "POST", body: { days: 1 } }), "Hidden until tomorrow"); setCur(next ? next.id : null); }
      else if (a && e.key === "o" && a.payload.entity) go("entities", a.payload.entity.id);
    };
    document.addEventListener("keydown", key); return () => document.removeEventListener("keydown", key);
  }, []);
  const check = async () => { setBusy(true); const r = await act(() => api(`${BASE}/scan`, { method: "POST" }), r => r.alerts ? `${plural(r.alerts, "new alert")}` : "Nothing new since the last check"); setBusy(false); return r; };
  const groups = [];
  for (const a of items) { const b = bucket(a.created_at); if (!groups.length || groups[groups.length - 1][0] !== b) groups.push([b, []]); groups[groups.length - 1][1].push(a); }
  const c = d ? d.counts : null;
  return html`<div class="alerts-page">
    <div class="page-head"><div><h1>Alerts</h1><p class="lede">What changed in the things you rely on: facts a newer source contradicts, facts whose end date has come, and changes to anything you watch. Each one shows the words that caused it.</p></div>
      <span class="grow"></span>
      ${c && c.unread > 0 && html`<button class="btn" onClick=${() => act(() => api(`${BASE}/read`, { method: "POST", body: {} }))}>Mark all read</button>`}
      ${c && c.open.all > 0 && stateQ === "open" && html`<button class="btn" onClick=${() => confirm(`Mark ${plural(items.length, "alert")} as done?`) && act(() => api(`${BASE}/done`, { method: "POST", body: { ids: items.map(a => a.id) } }), "All done")}>Mark these done</button>`}
      <button class="btn" disabled=${busy} onClick=${check}>${busy ? "Checking" : "Check now"}</button></div>
    ${d && !d.member && html`<p class="panel" style="padding:10px 14px;margin-bottom:14px">${t.me && t.me.setup ? html`Alerts are sent to people on the team. <a class="link" href=${href("team")}>Add the people who curate this ontology</a> first.`
      : "Choose who you are at the bottom left. Alerts are sent to a person on the team."}</p>`}
    <div class="ov alerts-grid">
      <div>
        <div class="toolbar"><div class="seg" role="group" aria-label="Kind of alert">
            ${[["", "All", "all"], ["contradiction", "Contradictions", "contradiction"], ["expiry", "Ending", "expiry"], ["change", "Changes", "change"]].map(([k, l, n]) => html`<button aria-pressed=${kind === k} onClick=${() => set({ kind: k })}>
              ${k && html`<span class="kdot k-${k}"><${KindIcon} kind=${k} size=${13}/></span>`}${l}<span class="n">${c ? c.open[n] : ""}</span></button>`)}</div>
          <span class="grow"></span>
          <div class="seg" role="group" aria-label="State">${[["open", "Open"], ["snoozed", "Snoozed"], ["done", "Done"]].map(([k, l]) => html`<button aria-pressed=${stateQ === k || (k === "open" && stateQ === "all")} onClick=${() => set({ state: k === "open" ? "" : k })}>${l}${k !== "open" && c && c[k] ? html`<span class="n">${c[k]}</span>` : null}</button>`)}</div></div>
        <${Loading} state=${state}>${() => items.length ? html`<div class="alert-stream">
            ${groups.map(([label, list]) => html`<h3 class="daysep"><span>${label}</span></h3>${list.map(a => html`<${AlertCard} key=${a.id} a=${a} current=${cur === a.id} canEdit=${canEdit} onSelect=${() => setCur(a.id)}/>`)}`)}
            <p class="keys"><span><kbd>j</kbd> <kbd>k</kbd> move</span><span><kbd>e</kbd> done</span><span><kbd>s</kbd> snooze</span><span><kbd>o</kbd> open the entity</span></p></div>`
          : html`<div class="panel empty alerts-empty"><${KindIcon} kind="change" size=${22}/><b>${stateQ === "done" ? "Nothing marked done yet" : stateQ === "snoozed" ? "Nothing is snoozed" : kind ? `No open ${KIND[kind].many.toLowerCase()}` : "You are all caught up"}</b>
              ${stateQ === "open" || stateQ === "all" ? (d.watches ? "Nothing you watch, confirmed or own has changed since you last cleared this list." : "Watch an entity on the right, or open any entity and press Watch. You are also told when a fact you confirmed stops being true.") : ""}</div>`}<//>
      </div>
      <aside class="alerts-side"><${Watching}/><${Prefs}/></aside>
    </div>
  </div>`;
}

// ---- on an entity page: what changed here that I have not dealt with ------------------------------------------
export function EntityAlerts({ entityId }) {
  const state = useData(() => api(BASE, { params: { entity_id: entityId, state: "open" } }), [entityId]);
  useEffect(() => bus.on("alerts", state.reload), [state.reload]);
  const items = state.data ? state.data.items : [];
  if (!items.length) return null;
  const done = a => act(() => api(`${BASE}/${a.id}/state`, { method: "POST", body: { state: "done" } }), "Done");
  return html`<div class="alert-strip" role="region" aria-label="Alerts about this entity">
    <h3>${plural(items.length, "open alert")} about this entity<a class="link small" href=${href("alerts")}>See all alerts</a></h3>
    ${items.slice(0, 4).map(a => html`<div class="k-${a.kind}"><span class="kdot k-${a.kind}"><${KindIcon} kind=${a.kind} size=${13}/></span>
      <a class="grow" href=${href("alerts", a.id)}>${a.title}</a><time>${when(a.created_at)}</time><button class="btn sm quiet" onClick=${() => done(a)}>Done</button></div>`)}
    ${items.length > 4 && html`<a class="link small" href=${href("alerts")}>and ${items.length - 4} more</a>`}
  </div>`;
}
