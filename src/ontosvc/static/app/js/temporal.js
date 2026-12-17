// Both time axes in the workbench: the time bar that moves every screen to a point in time, an entity's
// timeline, the valid-by-known chart of one property, the history of one fact, and the compare screen.
import { html, useState, useEffect, useRef, useCallback, useMemo, api, useData, useOutside, bus, href, timeView, Modal, Loading, toast, act, reviewer, plural } from "./ui.js";

const DAY = 86400000;
const ms = v => (v ? new Date(v.length === 10 ? v + "T00:00:00Z" : v).getTime() : null);
const day = v => (v ? new Date(ms(v)).toLocaleDateString([], { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }) : "");
const moment = v => (v ? new Date(v).toLocaleString([], { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit" }) : "");
const span = (f, t) => (f || t ? `${f ? day(f) : "unknown start"} to ${t ? day(t) : "now"}` : "no dates known");
const localInput = iso => { if (!iso) return ""; const d = new Date(iso); return new Date(d - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16); };
const WHO = { human: "a person", agent: "the agents", seed: "the seed schema", system: "the system" };

export function useTime() {
  const [t, set] = useState(timeView.get());
  useEffect(() => bus.on("time", () => set(timeView.get())), []);
  return t;
}

// ---- the time bar: one control in the top bar that moves every screen ----------------------------------
export function TimeBar() {
  const t = useTime();
  const [open, setOpen] = useState(false);
  const [axes, setAxes] = useState(null);
  const ref = useRef();
  useOutside(ref, useCallback(() => setOpen(false), []));
  useEffect(() => { if (open) api("/temporal/axes").then(setAxes, () => {}); }, [open]);
  const active = t.valid_at || t.tx_at;
  const marks = useMemo(() => (axes ? [...new Set(axes.tx_marks.map(m => m.at))] : []), [axes]);
  const idx = t.tx_at ? Math.max(0, marks.findLastIndex(m => new Date(m + "Z") <= new Date(t.tx_at))) : marks.length;
  const setTx = i => timeView.set({ ...t, tx_at: i >= marks.length ? "" : new Date(new Date(marks[i] + "Z").getTime() + 999).toISOString() });
  return html`<div class="timebar ${active ? "on" : ""}" ref=${ref}>
    <button class="btn ${active ? "" : "quiet"}" aria-expanded=${open} onClick=${() => setOpen(!open)} title="Look at a point in time">
      <svg width="14" height="14" viewBox="0 0 14 14" aria-hidden="true"><circle cx="7" cy="7" r="5.6" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M7 3.8V7l2.3 1.6" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg>
      ${active ? html`<span>${t.valid_at ? "World on " + day(t.valid_at) : "World now"}${t.tx_at ? ", as known " + moment(t.tx_at) : ""}</span>` : "Now"}</button>
    ${open && html`<div class="timepop panel">
      <label><b>The world on</b><span class="faint small">Show what was true on this day. Empty means today.</span>
        <input class="field" type="date" value=${t.valid_at || ""} onChange=${e => timeView.set({ ...t, valid_at: e.target.value })}/></label>
      <label><b>As we knew it on</b><span class="faint small">Show what the knowledge base held at this moment, before later sources and corrections. Empty means everything known today.</span>
        <input class="field" type="datetime-local" value=${localInput(t.tx_at)} onChange=${e => timeView.set({ ...t, tx_at: e.target.value ? new Date(e.target.value).toISOString() : "" })}/></label>
      ${marks.length > 1 && html`<label><span class="faint small">Step through the ${marks.length} moments our knowledge changed</span>
        <input type="range" min="0" max=${marks.length} value=${idx} onInput=${e => setTx(+e.target.value)} aria-label="Moment of knowledge"/>
        <span class="row small"><span class="faint">${moment(marks[0] + "Z")}</span><span class="grow"></span><span class="faint">now</span></span></label>`}
      <div class="row"><button class="btn sm" disabled=${!active} onClick=${() => timeView.set({})}>Back to now</button>
        <a class="btn sm quiet" href=${href("time")} onClick=${() => setOpen(false)}>Compare two points</a></div>
    </div>`}
  </div>`;
}

export function TimeBanner() {
  const t = useTime();
  if (!t.valid_at && !t.tx_at) return null;
  return html`<div class="timebanner" role="status">
    <span>You are looking at ${t.valid_at ? html`the world on <b>${day(t.valid_at)}</b>` : "the world today"}${t.tx_at ? html`, as we knew it on <b>${moment(t.tx_at)}</b>` : ", with everything we know today"}. Editing is off while you look at another time.</span>
    <button class="btn sm" onClick=${() => timeView.set({})}>Back to now</button></div>`;
}

// ---- drawing helpers ---------------------------------------------------------------------------------
function scale(lo, hi, a, b) { const k = (b - a) / Math.max(1, hi - lo); return v => a + (v - lo) * k; }
function ticks(lo, hi, max = 8) {
  const out = [], d = new Date(lo);
  d.setUTCDate(1); d.setUTCHours(0, 0, 0, 0);
  const months = Math.max(1, Math.round((hi - lo) / DAY / 30)), step = Math.max(1, Math.ceil(months / max));
  for (let i = 0; i < 400 && d.getTime() <= hi; i++) { if (d.getTime() >= lo) out.push(d.getTime()); d.setUTCMonth(d.getUTCMonth() + step); }
  return out;
}
const tickLabel = v => new Date(v).toLocaleDateString([], { month: "short", year: "2-digit", timeZone: "UTC" });
const barClass = b => (b.state === "pending" ? "held" : b.state === "rejected" || b.state === "retracted" ? "out" : b.assertion_status !== "asserted" ? "neg" : b.valid_to && ms(b.valid_to) <= Date.now() ? "past" : "live");

// ---- an entity along valid time ----------------------------------------------------------------------
export function EntityTimeline({ entityId }) {
  const t = useTime();
  const [tx, setTx] = useState(null);   // local scrub of the knowledge axis; null follows the time bar
  const [pick, setPick] = useState(null);
  const [plane, setPlane] = useState(null);
  const state = useData(() => api(`/temporal/timeline/${entityId}`, { params: tx ? { tx_at: tx } : {} }), [entityId, tx, t.tx_at]);
  const box = useRef(), [w, setW] = useState(760);
  useEffect(() => { const f = () => box.current && setW(Math.max(420, box.current.clientWidth - 30)); f(); addEventListener("resize", f); return () => removeEventListener("resize", f); }, []);
  return html`<section class="timeline panel" ref=${box}>
    <header><h2>Timeline</h2><span class="faint small">When each fact was true. Bars are drawn along the days of the world, not the days we read about them.</span><span class="grow"></span><a class="btn sm" href=${href("timeline", entityId)}>Play it back on both time axes</a></header>
    <${Loading} state=${state}>${d => {
      const lanes = d.lanes.filter(l => l.bars.some(b => b.valid_from || b.valid_to));
      if (!lanes.length) return html`<div class="empty"><b>Nothing dated yet</b>No fact about this entity has a known start or end.</div>`;
      const all = lanes.flatMap(l => l.bars);
      const now = Date.now(), view = ms(t.valid_at);
      let lo = Math.min(...all.map(b => ms(b.valid_from) ?? ms(b.valid_to) ?? now)), hi = Math.max(now, ...all.map(b => ms(b.valid_to) ?? ms(b.valid_from) ?? now));
      const pad = Math.max(10 * DAY, (hi - lo) * 0.06); lo -= pad; hi += pad;
      const L = 150, R = 12, x = scale(lo, hi, L, w - R), row = 26;
      let y = 22; const rows = [];
      for (const l of lanes) {   // overlapping bars of one property get their own row
        const tracks = [];
        for (const b of l.bars) { const s = ms(b.valid_from) ?? lo, e = ms(b.valid_to) ?? hi; let k = tracks.findIndex(end => end <= s); if (k < 0) { k = tracks.length; tracks.push(0); } tracks[k] = e; b._k = k; }
        rows.push({ l, y, n: tracks.length }); y += tracks.length * row + 8;
      }
      const marks = d.tx_marks, mi = tx ? Math.max(0, marks.findLastIndex(m => m <= tx)) : marks.length - 1;
      return html`<div>
        <svg width=${w} height=${y + 6} class="tl" role="img" aria-label="Timeline of facts along valid time">
          ${ticks(lo, hi, Math.floor(w / 110)).map(v => html`<g><line x1=${x(v)} x2=${x(v)} y1="16" y2=${y} class="grid"/><text x=${x(v) + 3} y="11" class="tick">${tickLabel(v)}</text></g>`)}
          ${rows.map(({ l, y: ry, n }) => html`<g>
            <text x="0" y=${ry + 15} class="lane"><title>${l.property}${l.inverse ? " (pointing here)" : ""}</title>${(l.inverse ? "← " : "") + (l.property.length > 20 ? l.property.slice(0, 19) + "…" : l.property)}</text>
            <line x1=${L} x2=${w - R} y1=${ry + n * row + 3} y2=${ry + n * row + 3} class="rule"/>
            ${l.bars.map(b => { const x1 = x(ms(b.valid_from) ?? lo), x2 = x(ms(b.valid_to) ?? hi), bw = Math.max(3, x2 - x1), by = ry + b._k * row;
              const txt = String(b.value ?? ""), room = Math.floor((bw - 10) / 6.6);
              return html`<g class="bar ${barClass(b)} ${b.valid_from ? "" : "nostart"} ${b.valid_to ? "" : "open"}" tabindex="0" role="button" onClick=${() => setPick(b)} onKeyDown=${e => e.key === "Enter" && setPick(b)}>
                <title>${txt}: ${span(b.valid_from, b.valid_to)}${b.locked ? " (set by a person)" : ""}. Select for its history.</title>
                <rect x=${x1} y=${by + 2} width=${bw} height=${row - 6} rx="3"/>
                ${room >= 3 && html`<text x=${x1 + 6} y=${by + 16}>${txt.length > room ? txt.slice(0, room - 1) + "…" : txt}</text>`}
                ${b.locked && bw > 16 && html`<circle cx=${x2 - 7} cy=${by + row / 2 - 1} r="2.5" class="pin"/>`}</g>`; })}
            ${l.cardinality === "one" && !l.inverse && html`<text x=${L - 8} y=${ry + 15} class="more" text-anchor="end" tabindex="0" role="button" onClick=${() => setPlane(l)} onKeyDown=${e => e.key === "Enter" && setPlane(l)}><title>Show what we believed about this over time</title>▦</text>`}</g>`)}
          <g><line x1=${x(now)} x2=${x(now)} y1="14" y2=${y} class="now"/><text x=${x(now) - 3} y=${y + 4} class="tick" text-anchor="end">today</text></g>
          ${view && view >= lo && view <= hi && html`<line x1=${x(view)} x2=${x(view)} y1="14" y2=${y} class="viewed"/>`}
        </svg>
        <div class="legend small"><span class="k live"></span>holds now<span class="k past"></span>ended<span class="k held"></span>held back<span class="k neg"></span>denied or hypothetical<span class="k out"></span>rejected or withdrawn<span class="dot"></span>set by a person</div>
        ${marks.length > 1 && html`<label class="scrub small"><span>What we knew: <b>${tx ? moment(tx) : t.tx_at ? moment(t.tx_at) : "everything, as of now"}</b></span>
          <input type="range" min="0" max=${marks.length - 1} value=${mi} onInput=${e => setTx(+e.target.value >= marks.length - 1 ? null : marks[+e.target.value])} aria-label="Replay what we knew"/>
          <span class="faint">Drag left to see the timeline as it looked before later sources and corrections arrived.</span></label>`}
      </div>`; }}<//>
    ${pick && html`<${FactHistory} id=${pick.id} onClose=${() => setPick(null)}/>`}
    ${plane && html`<${PlaneDialog} entityId=${entityId} lane=${plane} onClose=${() => setPlane(null)}/>`}
  </section>`;
}

// ---- the history of one fact: every belief we held about it ---------------------------------------------
const FIELD = { valid: "when it was true", valid_from: null, valid_to: null, status: "state", confidence: "confidence", locked: "locked", features: null,
  object_id: "points to", value: "value", value_norm: null, property_id: "property", subject_id: "subject", assertion_status: "reading", merged_into: "merged into", ontology_version: null };
const STATE = { committed: "available", superseded: "ended", pending: "held back", rejected: "rejected", retracted: "withdrawn", merged: "merged into another fact" };

export function FactHistory({ id, onClose }) {
  const state = useData(() => api(`/temporal/history/fact/${id}`), [id]);
  const [edit, setEdit] = useState(null);
  const off = timeView.active();
  return html`<${Modal} title="History of this fact" onClose=${onClose}><div class="fhist">
    <${Loading} state=${state}>${d => { const last = d.versions[d.versions.length - 1];
      return html`<p class="dim" style="margin:2px 0 12px">${last.label}</p>
      <ol>${d.versions.map((v, i) => html`<li class=${v.tx_to ? "" : "cur"}>
        <div class="row"><b>${i === 0 ? "First recorded" : v.tx_to ? "Changed" : "Current belief"}</b><span class="faint small">${moment(v.tx_from)}${v.tx_to ? " until " + moment(v.tx_to) : ""}</span>
          <span class="grow"></span><span class="tag">${WHO[v.author_kind] || v.author_kind}${v.author && v.author_kind === "human" ? ": " + v.author : ""}</span></div>
        <div class="small">True ${span(v.valid_from, v.valid_to)}. ${STATE[v.fact.state] ? "State: " + STATE[v.fact.state] + "." : ""}</div>
        ${i > 0 && html`<ul class="small">${Object.entries(v.changed).filter(([k]) => FIELD[k]).map(([k, c]) => html`<li>${FIELD[k]}: ${k === "valid" ? html`${span(...c.from)} <i>became</i> ${span(...c.to)}`
          : k === "status" ? html`${STATE[c.from] || c.from} <i>became</i> ${STATE[c.to] || c.to}` : html`${String(c.from)} <i>became</i> ${String(c.to)}`}</li>`)}</ul>`}
        ${v.reason && html`<div class="faint small">Why: ${v.reason}</div>`}</li>`)}</ol>
      ${edit ? html`<form class="row" style="margin-top:12px;flex-wrap:wrap" onSubmit=${e => { e.preventDefault();
          act(() => api(`/temporal/facts/${id}/validity`, { method: "POST", body: { valid_from: edit.f || null, valid_to: edit.t || null, reviewer: reviewer(), reason: "set in the workbench" } }), "Saved when this fact was true. It is locked now.").then(r => r && (setEdit(null), state.reload())); }}>
          <label class="small">True from <input class="field" type="date" value=${edit.f} onInput=${e => setEdit({ ...edit, f: e.target.value })}/></label>
          <label class="small">until <input class="field" type="date" value=${edit.t} onInput=${e => setEdit({ ...edit, t: e.target.value })}/></label>
          <button class="btn primary">Save</button><button type="button" class="btn quiet" onClick=${() => setEdit(null)}>Cancel</button></form>`
        : html`<div class="row" style="margin-top:14px"><button class="btn" disabled=${off} title=${off ? "Go back to now to edit" : ""} onClick=${() => setEdit({ f: (last.valid_from || "").slice(0, 10), t: (last.valid_to || "").slice(0, 10) })}>Set when it was true</button>
          <a class="btn quiet" href=${href("item", "fact/" + id)} onClick=${onClose}>Open the fact</a><span class="grow"></span><button class="btn quiet" onClick=${onClose}>Close</button></div>`}`; }}<//>
  </div><//>`;
}

// ---- both axes at once: what we believed (up) about when it was true (across) ---------------------------
const COLORS = ["var(--c0)", "var(--c1)", "var(--c2)", "var(--c3)", "var(--c4)", "var(--c5)", "var(--c6)", "var(--c7)"];
function PlaneDialog({ entityId, lane, onClose }) {
  const state = useData(() => api(`/temporal/plane/${entityId}/${lane.property_id}`), [entityId, lane.property_id]);
  const [hover, setHover] = useState(null);
  return html`<${Modal} title=${`${lane.property}: what we believed, and when`} onClose=${onClose}><div class="plane">
    <${Loading} state=${state}>${d => {
      const rects = d.rects.filter(r => !["merged", "rejected", "retracted", "pending"].includes(r.state) && r.assertion_status === "asserted");
      if (!rects.length) return html`<div class="empty"><b>Nothing to draw</b>No available value has been recorded for this property.</div>`;
      const now = Date.now(), W = 640, H = 300, L = 118, B = 30;
      let vlo = Math.min(...rects.map(r => ms(r.valid_from) ?? now)), vhi = Math.max(now, ...rects.map(r => ms(r.valid_to) ?? ms(r.valid_from) ?? now));
      vlo -= (vhi - vlo) * 0.06 + 5 * DAY; vhi += (vhi - vlo) * 0.04;
      const txs = [...new Set(rects.flatMap(r => [r.tx_from, r.tx_to]).filter(Boolean))].sort();
      // knowledge usually arrives in bursts, so the vertical axis is ordinal: one band per moment of change
      const band = (H - B - 14) / txs.length, ty = v => (v ? H - B - txs.indexOf(v) * band : 14 - 0), x = scale(vlo, vhi, L, W - 10);
      const sameDay = new Set(txs.map(v => v.slice(0, 10))).size === 1;
      const txLabel = v => new Date(v).toLocaleString([], sameDay ? { hour: "2-digit", minute: "2-digit", second: "2-digit" } : { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
      const values = [...new Set(rects.map(r => String(r.value)))];
      return html`<div><svg width=${W} height=${H} role="img" aria-label="Valid time across, the time we knew it upward">
        ${ticks(vlo, vhi, 6).map(v => html`<g><line x1=${x(v)} x2=${x(v)} y1="10" y2=${H - B} class="grid"/><text x=${x(v) + 3} y=${H - B + 13} class="tick">${tickLabel(v)}</text></g>`)}
        ${txs.map((v, i) => html`<g><line x1=${L} x2=${W - 10} y1=${ty(v)} y2=${ty(v)} class="grid"/>${(i === 0 || i === txs.length - 1 || txs.length < 9) && html`<text x=${L - 5} y=${ty(v) + 3} class="tick" text-anchor="end">${txLabel(v)}</text>`}</g>`)}
        ${rects.map(r => { const x1 = x(ms(r.valid_from) ?? vlo), x2 = x(ms(r.valid_to) ?? vhi), y2 = ty(r.tx_from), y1 = r.tx_to ? ty(r.tx_to) : 12;
          return html`<rect x=${x1} y=${y1} width=${Math.max(2, x2 - x1 - 1)} height=${Math.max(2, y2 - y1 - 1)} fill=${COLORS[values.indexOf(String(r.value)) % 8]} fill-opacity=${hover && hover !== r ? .35 : .85}
            onMouseEnter=${() => setHover(r)} onMouseLeave=${() => setHover(null)}><title>${r.value}: true ${span(r.valid_from, r.valid_to)}; believed from ${moment(r.tx_from)}${r.tx_to ? " until " + moment(r.tx_to) : ""}</title></rect>`; })}
        <text x=${(L + W) / 2} y=${H - 2} class="axis" text-anchor="middle">when it was true in the world →</text>
        <text x="12" y=${H / 2} class="axis" text-anchor="middle" transform=${`rotate(-90 12 ${H / 2})`}>what we knew, later upward →</text>
      </svg>
      <div class="legend small">${values.map((v, i) => html`<span class="k" style=${`background:${COLORS[i % 8]}`}></span>${v}`)}</div>
      <p class="small dim" style="margin-top:8px;min-height:2.9em">${hover ? html`<b>${hover.value}</b>: true ${span(hover.valid_from, hover.valid_to)}. We believed this from ${moment(hover.tx_from)}${hover.tx_to ? " until " + moment(hover.tx_to) : " and still do"}${hover.reason ? ` (${hover.reason})` : ""}.`
        : "Read a row across to see the timeline as we understood it at that moment. Read a column upward to see how our belief about one day changed. The top row is what we believe now."}</p></div>`; }}<//>
    <div class="row"><span class="grow"></span><button class="btn quiet" onClick=${onClose}>Close</button></div></div><//>`;
}

// ---- compare two points -----------------------------------------------------------------------------
const KINDS = [["assertions", "Facts"], ["entities", "Entities"], ["class", "Classes"], ["property", "Properties"], ["evidence", "Evidence"], ["review_tags", "Review status"]];
function PointInput({ label, value, onChange }) {
  return html`<fieldset class="point"><legend>${label}</legend>
    <label class="small">The world on <input class="field" type="date" value=${value.valid || ""} onInput=${e => onChange({ ...value, valid: e.target.value })}/></label>
    <label class="small">As we knew it on <input class="field" type="datetime-local" value=${localInput(value.tx)} onInput=${e => onChange({ ...value, tx: e.target.value ? new Date(e.target.value).toISOString() : "" })}/></label>
    <span class="faint small">${value.valid || value.tx ? "" : "Empty means today, with everything we know."}</span></fieldset>`;
}

export function TimeView({ query }) {
  const [a, setA] = useState({ valid: query.from_valid || "", tx: query.from_tx || "" }), [b, setB] = useState({ valid: query.to_valid || "", tx: query.to_tx || "" });
  const [kind, setKind] = useState(query.kind || "assertions");
  const [axes, setAxes] = useState(null);
  useEffect(() => { api("/temporal/axes").then(x => { setAxes(x); if (!query.from_tx && !query.from_valid && x.tx_marks.length > 1) setA(v => (v.tx || v.valid ? v : { ...v, tx: new Date(new Date(x.tx_marks[Math.floor(x.tx_marks.length / 2)].at + "Z").getTime() + 999).toISOString() })); }, () => {}); }, []);
  const same = a.valid === b.valid && a.tx === b.tx;
  const state = useData(() => same ? Promise.resolve(null) : api("/temporal/diff", { params: { kind, from_valid: a.valid, from_tx: a.tx, to_valid: b.valid, to_tx: b.tx } }), [kind, a.valid, a.tx, b.valid, b.tx]);
  const check = useData(() => api("/temporal/check"), []);
  const line = v => html`<li><span>${v.label || v.id}</span><span class="faint small">${v.kind === "assertions" ? "true " + span(v.valid_from, v.valid_to) : ""}</span>
    ${v.kind === "assertions" && html`<a class="link small" href=${href("entities", v.fact.subject_id)}>open</a>`}</li>`;
  const axis = a.tx !== b.tx && a.valid === b.valid ? "Only our knowledge differs between the two points, so this is what we learned or corrected."
    : a.tx === b.tx && a.valid !== b.valid ? "Only the day differs, so this is how the world changed between the two days, as far as we know." : "Both the day and our knowledge differ.";
  return html`<div style="max-width:980px">
    <div class="page-head"><div><h1>Time</h1><p class="lede">Everything here has two dates: when it was true in the world, and when we found out. Pick two points to see what differs between them. Use the clock in the top bar to move every other screen to a point in time.</p></div></div>
    <div class="row points"><${PointInput} label="From" value=${a} onChange=${setA}/><span class="arrow" aria-hidden="true">→</span><${PointInput} label="To" value=${b} onChange=${setB}/>
      <div class="seg" role="group" aria-label="What to compare">${KINDS.map(([k, l]) => html`<button aria-pressed=${kind === k} onClick=${() => setKind(k)}>${l}</button>`)}</div></div>
    ${same ? html`<div class="empty"><b>The two points are the same</b>Change a date on either side.</div>` : html`<${Loading} state=${state}>${d => d && html`<div>
      <p class="dim" style="margin:14px 0 10px">${axis} ${plural(d.added.length, "thing")} appeared, ${d.removed.length} went away, ${d.changed.length} changed.</p>
      <div class="diff3">
        <section class="panel"><header><h2>Appeared</h2><span class="count">${d.added.length}</span></header><ul>${d.added.slice(0, 200).map(line)}${!d.added.length && html`<li class="faint">Nothing</li>`}</ul></section>
        <section class="panel"><header><h2>Went away</h2><span class="count">${d.removed.length}</span></header><ul>${d.removed.slice(0, 200).map(line)}${!d.removed.length && html`<li class="faint">Nothing</li>`}</ul></section>
        <section class="panel"><header><h2>Changed</h2><span class="count">${d.changed.length}</span></header><ul>${d.changed.slice(0, 200).map(c => html`<li><span>${c.label}</span>
          <span class="faint small">${Object.entries(c.fields).filter(([k]) => FIELD[k] !== null && k !== "created_at").slice(0, 4).map(([k, f]) => k === "valid" ? `true ${span(...f.from)} became ${span(...f.to)}` : `${FIELD[k] || k}: ${JSON.stringify(f.from)} became ${JSON.stringify(f.to)}`).join("; ")}${c.author ? ` (by ${c.author})` : ""}</span></li>`)}${!d.changed.length && html`<li class="faint">Nothing</li>`}</ul></section>
      </div></div>`}<//>`}
    <p class="small faint" style="margin-top:18px">${axes ? `${axes.versions.toLocaleString()} versions on record. Nothing is ever overwritten: a change closes the old version and adds a new one.` : ""}
      ${check.data ? (check.data.ok ? " The record is consistent: no moment has two answers." : " Warning: the consistency check found problems; see /temporal/check.") : ""}</p>
  </div>`;
}
