// Working as a team: who you are, who else is here, talk, assignment, ownership, saved views, exports.
// Everything in this file is shared by the screens; the screens themselves are in their own files.
import { html, useState, useEffect, useRef, useCallback, api, act, bus, reviewer, setReviewer, setToken, useOutside, Menu, Modal, download, href, when, plural, toast, af } from "./ui.js";

// ---- one small store: me, and the marks (talk, assignee, owner) on every item ----------------------
const store = { me: null, marks: {}, here: [], unread: 0 };
let loading = null;
export function loadTeam() {
  if (loading) return loading;
  loading = Promise.all([api("/ui/team/me"), api("/ui/team/marks")]).then(([me, marks]) => { store.me = me; store.marks = marks; bus.emit("team"); }, () => {})
    .finally(() => { loading = null; });
  return loading;
}
let timer;
bus.on("changed", () => { clearTimeout(timer); timer = setTimeout(loadTeam, 150); });
bus.on("identity", loadTeam);
export function useTeam() {
  const [, tick] = useState(0);
  useEffect(() => bus.on("team", () => tick(n => n + 1)), []);
  return store;
}
export const can = what => !store.me || store.me.can[what];
const ROLE = { viewer: "Viewer", curator: "Curator", steward: "Steward", admin: "Admin" };
export const roleName = r => ROLE[r] || r;

// ---- heartbeat: presence, unread count, and reloading when someone else changed something -------------
export function usePulse(route) {
  const last = useRef("");
  useEffect(() => {
    const beat = quiet => api("/ui/team/pulse", { method: "POST", body: { route } }).then(p => {
      store.here = p.here; store.unread = p.unread; bus.emit("team");
      const typing = document.activeElement && document.activeElement.closest("input, textarea, select, .editor, .modal");
      if (quiet !== true && last.current && last.current !== p.stamp && !typing) bus.emit("changed");
      if (quiet === true || !typing) last.current = p.stamp;
    }, () => {});
    const off = bus.on("changed", () => beat(true));   // after any write here, catch up without reloading twice
    beat();
    const t = setInterval(() => !document.hidden && beat(), 8000);
    return () => { clearInterval(t); off(); };
  }, [route]);
}

// ---- people ---------------------------------------------------------------------------------------
const hue = name => { let h = 0; for (const ch of name || "") h = (h * 31 + ch.charCodeAt(0)) >>> 0; return h % 8; };
export function Avatar({ name, size = 20, title }) {
  if (!name) return null;
  const parts = name.trim().split(/\s+/), ini = (parts[0][0] + (parts.length > 1 ? parts[parts.length - 1][0] : "")).toUpperCase();
  return html`<span class="avatar" title=${title || name} style="width:${size}px;height:${size}px;font-size:${Math.round(size * 0.44)}px;background:var(--c${hue(name)})">${ini}</span>`;
}
export const Person = ({ name }) => name ? html`<span class="person"><${Avatar} name=${name} size=${18}/>${name}</span>` : null;

export function MemberSelect({ value, onChange, none = "Nobody", cls = "field" }) {
  const t = useTeam();
  const list = t.me ? t.me.members : [];
  return html`<select class=${cls} value=${value || ""} onChange=${e => onChange(e.target.value || null)} aria-label="Person">
    <option value="">${none}</option>${list.map(m => html`<option value=${m.name}>${m.name}${m.name === (t.me && t.me.name) ? " (me)" : ""}</option>`)}</select>`;
}

// Who you are. With a team set up, you pick yourself from it; before that, a name is enough.
export function Identity() {
  const t = useTeam();
  const [who, setWho] = useState(reviewer());
  const me = t.me;
  if (!me) return null;
  if (me.mode === "members") return html`<div class="ident"><${Avatar} name=${me.name} size=${26}/><div><b>${me.name}</b><small>${roleName(me.role)}</small></div>
    <button class="linkish" onClick=${() => { setToken(""); location.reload(); }}>Sign out</button></div>`;
  if (!me.members.length) return html`<label>Reviewing as<input value=${who} aria-label="Your name, recorded with every change" onInput=${e => { setWho(e.target.value); setReviewer(e.target.value); }}/>
    <a href=${href("team")} style="text-decoration:underline">Set up your team</a></label>`;
  return html`<div class="ident"><${Avatar} name=${me.member ? me.name : "?"} size=${26}/>
    <div style="min-width:0"><select aria-label="Who you are" value=${me.member ? me.name : ""} onChange=${e => { setReviewer(e.target.value); setWho(e.target.value); bus.emit("changed"); }}>
      ${!me.member && html`<option value="">Choose who you are</option>`}${me.members.map(m => html`<option value=${m.name}>${m.name}</option>`)}</select>
      <small>${me.member ? roleName(me.role) : "Not on the team yet"}</small></div></div>`;
}

export function Presence() {
  const t = useTeam();
  if (!t.here.length) return null;
  return html`<span class="presence" aria-label="Also here now">${t.here.slice(0, 5).map(p => html`<a href=${p.route || "#/overview"} title="${p.name} is here now. Click to see what they are looking at."><${Avatar} name=${p.name} size=${24} title="${p.name} is here now"/></a>`)}</span>`;
}

export function Bell() {
  const t = useTeam();
  return html`<a class="bell" href=${href("inbox")} title=${t.unread ? `${t.unread} unread` : "Inbox"} aria-label="Inbox, ${t.unread} unread">
    <svg width="17" height="17" viewBox="0 0 17 17" aria-hidden="true"><path d="M8.5 2a4.3 4.3 0 0 0-4.3 4.3v2.6L2.8 12h11.4l-1.4-3.1V6.3A4.3 4.3 0 0 0 8.5 2z" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linejoin="round"/><path d="M6.8 14a1.8 1.8 0 0 0 3.4 0" fill="none" stroke="currentColor" stroke-width="1.5"/></svg>
    ${t.unread > 0 && html`<b>${t.unread}</b>`}</a>`;
}

// ---- stale edits ------------------------------------------------------------------------------------
export function ConflictDialog() {
  const [c, setC] = useState(null);
  useEffect(() => bus.on("conflict", setC), []);
  if (!c) return null;
  const close = fn => { setC(null); fn(); };
  return html`<${Modal} title="Someone else changed this" onClose=${() => close(c.cancel)}>
    <p><${Person} name=${c.conflict.by}/> changed it ${when(c.conflict.at)}, after you opened it:</p>
    <p class="panel" style="padding:8px 12px"><b>${c.conflict.text}</b></p>
    <p class="help">Your change has not been saved. Look at theirs first, or save yours on top of it. Both stay in the history either way.</p>
    <div class="row"><button class="btn primary" onClick=${() => close(c.cancel)}>Show me the latest</button>
      <button class="btn" onClick=${() => close(c.retry)}>Save mine anyway</button></div><//>`;
}

// ---- talk -----------------------------------------------------------------------------------------
const body = text => text.split(/(@\[[^\]]+\])/).map(part => part.startsWith("@[") ? html`<span class="mention">@${part.slice(2, -1)}</span>` : part);

function Compose({ onSend, placeholder, small }) {
  const t = useTeam();
  const [v, setV] = useState(""), [pick, setPick] = useState(null);
  const ref = useRef();
  const type = e => { const val = e.target.value; setV(val); const m = /(^|\s)@([\w.\-]*)$/.exec(val.slice(0, e.target.selectionStart)); setPick(m ? m[2].toLowerCase() : null); };
  const names = pick == null || !t.me ? [] : t.me.members.filter(m => m.name.toLowerCase().includes(pick)).slice(0, 6);
  const insert = name => { const el = ref.current, at = el.selectionStart, before = v.slice(0, at).replace(/@[\w.\-]*$/, `@[${name}] `); setV(before + v.slice(at)); setPick(null); el.focus(); };
  const send = async () => { if (!v.trim()) return; if (await onSend(v.trim())) setV(""); };
  return html`<div class="compose"><textarea class="field" ref=${ref} style=${small ? "min-height:44px" : ""} placeholder=${placeholder} value=${v} onInput=${type}
      onKeyDown=${e => { if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); send(); } if (e.key === "Enter" && names.length && pick != null) { e.preventDefault(); insert(names[0].name); } }}></textarea>
    ${names.length > 0 && html`<div class="results" style="position:static;margin-top:2px">${names.map(m => html`<a href="#" onClick=${e => { e.preventDefault(); insert(m.name); }}><${Avatar} name=${m.name} size=${18}/><b>${m.name}</b><span class="hint">${roleName(m.role)}</span></a>`)}</div>`}
    <div class="row"><button class="btn sm primary" disabled=${!v.trim()} onClick=${send}>${small ? "Reply" : "Comment"}</button><span class="help">Type @ to mention someone. They get a notification.</span></div></div>`;
}

export function Discussion({ kind, id }) {
  const [threads, setThreads] = useState(null), [replyTo, setReplyTo] = useState(null), [showDone, setShowDone] = useState(false);
  const load = useCallback(() => api("/ui/team/comments", { params: { target_id: id } }).then(setThreads, () => setThreads([])), [id]);
  useEffect(() => { load(); return bus.on("changed", load); }, [load]);
  const post = (text, thread) => act(() => api("/ui/team/comments", { method: "POST", body: { target_kind: kind, target_id: id, body: text, thread_id: thread || null } }),
    r => r.mentions.length ? `Posted. ${r.mentions.join(", ")} will be told.` : "Posted");
  if (!threads) return html`<p class="help">Loading</p>`;
  const open = threads.filter(t => !t.resolved), done = threads.filter(t => t.resolved);
  return html`<div class="talk">
    ${!threads.length && html`<p class="help" style="margin-bottom:8px">No one has said anything about this yet. Ask a question, or say why it looks wrong.</p>`}
    ${[...open, ...(showDone ? done : [])].map(t => html`<div class="thread ${t.resolved ? "done" : ""}" key=${t.id}>
      ${t.comments.map(c => html`<div class="say"><${Avatar} name=${c.author} size=${22}/><div><b>${c.author}</b> <time>${when(c.created_at)}</time><p>${body(c.body)}</p></div></div>`)}
      <div class="row" style="margin-left:30px">${t.resolved ? html`<span class="faint small">Resolved by ${t.resolved_by}</span><button class="btn sm quiet" onClick=${() => act(() => api(`/ui/team/comments/${t.id}/resolve`, { method: "POST", body: { resolved: false } }), "Reopened")}>Reopen</button>`
        : html`<button class="btn sm quiet" onClick=${() => setReplyTo(replyTo === t.id ? null : t.id)}>Reply</button>
          <button class="btn sm quiet" onClick=${() => act(() => api(`/ui/team/comments/${t.id}/resolve`, { method: "POST", body: { resolved: true } }), "Resolved")}>Resolve</button>`}</div>
      ${replyTo === t.id && html`<div style="margin:6px 0 0 30px"><${Compose} small placeholder="Reply" onSend=${async v => { const r = await post(v, t.id); if (r) setReplyTo(null); return r; }}/></div>`}</div>`)}
    ${done.length > 0 && html`<p style="margin:6px 0"><button class="link small" onClick=${() => setShowDone(!showDone)}>${showDone ? "Hide" : "Show"} ${plural(done.length, "resolved discussion")}</button></p>`}
    <${Compose} placeholder="Start a discussion" onSend=${v => post(v)}/></div>`;
}

export function AssignControl({ kind, id }) {
  const t = useTeam();
  const cur = (t.marks[id] || {}).assignee || "";
  const set = who => act(() => api("/ui/team/assign", { method: "POST", body: { items: [{ kind, id }], assignee: who } }), who ? `Assigned to ${who}` : "No longer assigned");
  return html`<span class="row" style="gap:6px;flex-wrap:nowrap"><${Avatar} name=${cur} size=${20}/><${MemberSelect} value=${cur} onChange=${set} none="Not assigned"/>
    ${t.me && t.me.member && cur !== t.me.name && html`<button class="btn sm" onClick=${() => set(t.me.name)}>Take it</button>`}</span>`;
}

export function OwnerControl({ id }) {
  const t = useTeam();
  const cur = (t.marks[id] || {}).owner || "";
  return html`<span class="row" style="gap:6px;flex-wrap:nowrap"><${Avatar} name=${cur} size=${20}/><${MemberSelect} value=${cur} none="No owner"
    onChange=${who => act(() => api("/ui/team/owners", { method: "POST", body: { target_id: id, owner: who } }), who ? `${who} now owns this` : "Owner removed")}/></span>`;
}

// The small mark next to any item: open discussions and who has it. Click to talk about it or hand it over.
export function Marks({ kind, id, label, always }) {
  const t = useTeam();
  const m = t.marks[id] || {};
  if (!always && !m.n && !m.assignee) return html`<button class="marks ghost" title="Discuss or assign" aria-label="Discuss or assign" onClick=${e => { e.stopPropagation(); bus.emit("talk", { kind, id, label }); }}>
    <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><path d="M2 2.5h10v7H6.5L4 12V9.5H2z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg></button>`;
  return html`<button class="marks ${m.open ? "open" : ""}" title=${`${m.open ? plural(m.open, "open discussion") : m.n ? "Discussion resolved" : "No discussion"}${m.assignee ? `, assigned to ${m.assignee}` : ""}`}
    onClick=${e => { e.stopPropagation(); bus.emit("talk", { kind, id, label }); }}>
    <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><path d="M2 2.5h10v7H6.5L4 12V9.5H2z" fill=${m.open ? "currentColor" : "none"} stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>
    ${m.n ? html`<span class="num">${m.n}</span>` : always ? "Discuss" : null}${m.assignee && html`<${Avatar} name=${m.assignee} size=${17} title="Assigned to ${m.assignee}"/>`}</button>`;
}

export function TalkDrawer() {
  const [it, setIt] = useState(null);
  useEffect(() => bus.on("talk", setIt), []);
  useEffect(() => { if (!it) return; const k = e => e.key === "Escape" && !e.target.closest("textarea") && setIt(null); document.addEventListener("keydown", k); return () => document.removeEventListener("keydown", k); }, [it]);
  if (!it) return null;
  const isSchema = it.kind === "class" || it.kind === "property";
  return html`<div><div class="drawer-back" onClick=${() => setIt(null)}></div>
    <aside class="drawer talk-drawer" role="dialog" aria-label="Discussion">
      <header><div class="grow" style="min-width:0"><span class="faint small">${it.kind}</span><h2 style="overflow-wrap:anywhere">${it.label || "This item"}</h2></div>
        <button class="btn quiet" onClick=${() => setIt(null)}>Close</button></header>
      <div class="body">
        <dl class="kv" style="margin-bottom:16px">${it.kind !== "proposal" && html`<dt>Assigned to</dt><dd><${AssignControl} kind=${it.kind} id=${it.id}/></dd>`}
          ${isSchema && html`<dt>Owner</dt><dd><${OwnerControl} id=${it.id}/></dd>`}</dl>
        <${Discussion} kind=${it.kind} id=${it.id} key=${it.id}/>
      </div></aside></div>`;
}

// Hand a selection to someone.
export function AssignMenu({ kind, ids, onDone }) {
  const t = useTeam();
  if (!t.me || !t.me.members.length) return null;
  const set = who => act(() => api("/ui/team/assign", { method: "POST", body: { items: ids.map(id => ({ kind, id })), assignee: who } }),
    who ? `Assigned ${plural(ids.length, "item")} to ${who}` : "Cleared the assignment").then(r => r && onDone && onDone());
  return html`<${Menu} cls="up" button=${(open, toggle) => html`<button class="btn" aria-expanded=${open} onClick=${toggle}>Assign to</button>`}>
    ${t.me.members.map(m => html`<button class="plain" role="menuitem" onClick=${() => set(m.name)}><${Person} name=${m.name}/></button>`)}
    <button class="plain" role="menuitem" onClick=${() => set(null)}>Nobody</button><//>`;
}

// ---- saved views and export ------------------------------------------------------------------------
export function SavedViews({ view, query }) {
  const [list, setList] = useState([]), [name, setName] = useState(""), [shared, setShared] = useState(true), [saving, setSaving] = useState(false);
  const load = useCallback(() => api("/ui/team/views").then(setList, () => {}), []);
  useEffect(() => { load(); }, [load]);
  const mine = list.filter(v => v.view === view);
  const clean = Object.fromEntries(Object.entries(query).filter(([k, v]) => v !== "" && v != null && k !== "offset" && !(k === "sort" && (v === "name" || v === "recent")) && !(k === "state" && v === "live")));
  const save = async () => { const r = await act(() => api("/ui/team/views", { method: "POST", body: { name, view, query: clean, shared } }), `Saved “${name}”`); if (r) { setSaving(false); setName(""); load(); } };
  return html`<span class="row" style="gap:6px">
    <${Menu} left button=${(open, toggle) => html`<button class="btn" aria-expanded=${open} onClick=${toggle}>Views${mine.length ? html`<span class="n num">${mine.length}</span>` : null}</button>`}>
      ${mine.length ? mine.map(v => html`<div class="viewrow"><button class="plain" role="menuitem" onClick=${() => { location.hash = href(view, null, v.query); }}><b>${v.name}</b><small>${v.shared ? `Shared by ${v.owner}` : "Only you"}</small></button>
        <button class="x" aria-label="Delete ${v.name}" onClick=${e => { e.stopPropagation(); confirm(`Delete the view “${v.name}”?`) && act(() => api(`/ui/team/views/${v.id}`, { method: "DELETE" }), "Deleted the view").then(load); }}>×</button></div>`)
        : html`<p class="help" style="padding:6px 8px">No saved views for this screen. Set the filters you want, then save them.</p>`}<//>
    <button class="btn" disabled=${!Object.keys(clean).length} title=${Object.keys(clean).length ? "Keep these filters under a name" : "Set a filter first"} onClick=${() => setSaving(true)}>Save view</button>
    ${saving && html`<${Modal} title="Save these filters as a view" onClose=${() => setSaving(false)}>
      <div class="editor" style="margin:0"><label>Name<input class="field" ref=${af} value=${name} placeholder="Low confidence renewals" onInput=${e => setName(e.target.value)} onKeyDown=${e => e.key === "Enter" && name.trim() && save()}/></label>
        <label class="row" style="gap:6px"><input type="checkbox" checked=${shared} onChange=${e => setShared(e.target.checked)}/>Share with the team</label>
        <p class="help">Filters: ${Object.entries(clean).map(([k, v]) => `${k.replace(/_/g, " ")} = ${v}`).join(", ")}</p></div>
      <div class="row"><button class="btn primary" disabled=${!name.trim()} onClick=${save}>Save view</button><button class="btn quiet" onClick=${() => setSaving(false)}>Cancel</button></div><//>`}
  </span>`;
}

export function ExportMenu({ what, params, formats = ["csv", "jsonl"], label = "Export" }) {
  const NAME = { csv: ["CSV", "Opens in a spreadsheet"], jsonl: ["JSON Lines", "One record per line, for scripts"], md: ["Markdown", "A readable document"] };
  return html`<${Menu} button=${(open, toggle) => html`<button class="btn" aria-expanded=${open} onClick=${toggle}>${label}</button>`}>
    ${formats.map(f => html`<button class="plain" role="menuitem" onClick=${() => download(`/ui/team/export/${what}`, { ...params, format: f })}><b>${NAME[f][0]}</b><small>${NAME[f][1]}</small></button>`)}
    <p class="help" style="padding:4px 8px">Exports what the current filters show, with review status.</p><//>`;
}
