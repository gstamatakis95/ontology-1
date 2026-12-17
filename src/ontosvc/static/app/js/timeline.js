// Timeline: the graph, or one entity, at any point of both time axes. One slider moves the day in the world,
// the other moves what we knew. The page loads the film of the slice once (/temporal/film: every version of
// every fact in it) and works out each frame here, so dragging never waits for the network.
import { html, useState, useEffect, useRef, useMemo, api, useData, EntityPicker, href, go, plural, timeView, toast, bus } from "./ui.js";
import { FactHistory } from "./temporal.js";

if (!document.querySelector("link[data-timeline]")) {   // this screen brings its own stylesheet
  const l = Object.assign(document.createElement("link"), { rel: "stylesheet", href: "/app/timeline.css" });
  l.dataset.timeline = "1"; document.head.appendChild(l);
}

// ---- the model: pure functions over the film ------------------------------------------------------------
const DAY = 86400000;
const IN_WORLD = new Set(["committed", "superseded", "pending"]);
const BEFORE = "";   // a moment of knowledge before the first step: nothing is believed yet
const dms = s => (s == null ? null : Date.parse(s.length === 10 ? s + "T00:00:00Z" : s));
const floorDay = v => Math.floor(v / DAY) * DAY;
const iso = v => new Date(v).toISOString().slice(0, 10);
const DF = new Intl.DateTimeFormat([], { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" }), SF = new Intl.DateTimeFormat([], { day: "numeric", month: "short", timeZone: "UTC" });
const fmtDay = v => DF.format(v), fmtShort = v => SF.format(v);   // one formatter each: toLocaleDateString builds a new one per call
const fmtClock = s => new Date(s).toLocaleString([], { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
const fmtSpan = (a, b) => (a === -Infinity && b === Infinity ? "no dates known" : a === -Infinity ? `until ${fmtDay(b)}` : b === Infinity ? `from ${fmtDay(a)}` : `${fmtDay(a)} to ${fmtDay(b)}`);

export function prepare(film) {
  const facts = film.facts.map(f => ({ ...f, versions: f.versions.map(v => ({ ...v, a: v.vf ? dms(v.vf) : -Infinity, b: v.vt ? dms(v.vt) : Infinity })) }));
  const nodes = new Map(film.nodes.map(n => [n.id, n]));
  const of = new Map(film.nodes.map(n => [n.id, []]));
  for (const f of facts) { of.get(f.s).push(f); if (f.o) of.get(f.o).push(f); }
  const today = floorDay(dms(film.now));
  const lo0 = film.valid.min ? dms(film.valid.min) : today - 90 * DAY, hi0 = Math.max(today, film.valid.max ? dms(film.valid.max) : today);
  const pad = Math.max(7 * DAY, (hi0 - lo0) * 0.04);
  return { film, facts, nodes, of, steps: film.steps, pairs: film.pairs, today, lo: floorDay(lo0 - pad), hi: floorDay(hi0 + pad) + DAY,
    name: id => (nodes.get(id) || {}).name || id };
}
// The moment of knowledge after step k. k = 0 is before the first step; k = n is everything known now.
export const txOf = (m, k) => (k >= m.steps.length ? null : k <= 0 ? BEFORE : m.steps[k - 1].at);
const believed = (f, t) => f.versions.filter(v => (t == null ? v.tt == null : v.tf <= t && (v.tt == null || v.tt > t)));
// One fact at one point of the plane: do we know of it, and does it hold in the world on that day?
export function at(f, v, t) {
  const bs = believed(f, t);
  if (!bs.length) return { known: false, holds: false, ver: null, out: false, all: bs };
  const live = bs.filter(x => IN_WORLD.has(x.state)), hit = live.find(x => x.a <= v && v < x.b);
  return { known: true, holds: !!hit, ver: hit || live[live.length - 1] || bs[bs.length - 1], out: !live.length, all: live };
}
const tripleOf = (m, f) => `${m.name(f.s)} · ${f.label} · ${f.o ? m.name(f.o) : f.value}`;
// What differs between two points. Along knowledge: learned, withdrawn, dates corrected. Along the world: began, ended.
export function changes(m, A, B) {
  const out = [], tx = A.t !== B.t;
  for (const f of m.facts) {
    const a = at(f, A.v, A.t), b = at(f, B.v, B.t), neg = f.stance !== "asserted";
    const moved = a.ver && b.ver && (a.ver.a !== b.ver.a || a.ver.b !== b.ver.b);
    let kind = null;
    if (!a.holds && b.holds) kind = neg ? "denied" : "new";
    else if (a.holds && !b.holds) kind = "gone";
    else if (tx && a.known && b.known && !a.out && !b.out && moved) kind = "redated";
    else if (tx && !a.known && b.known && !b.out) kind = neg ? "denied" : "elsewhere";
    else if (tx && a.known && !a.out && b.out) kind = "gone";
    if (!kind) continue;
    const why = kind !== "gone" ? null : b.out ? "withdrawn" : tx && moved ? "redated" : "ended";
    out.push({ f, kind, why, ver: b.ver || a.ver, prev: a.ver, here: b.holds || a.holds, text: tripleOf(m, f) });
  }
  return out;
}
// Statements that cannot both be right and yet both hold at this point: two values of a single-valued property,
// or a statement together with its denial.
export function conflicts(m, v, t) {
  const bad = new Set(), one = new Map(), holds = f => at(f, v, t).holds;
  for (const f of m.facts) if (f.one && f.stance === "asserted" && holds(f)) { const k = f.s + "|" + f.p; (one.get(k) || one.set(k, []).get(k)).push(f); }
  for (const fs of one.values()) if (new Set(fs.map(f => f.o || f.value)).size > 1) fs.forEach(f => bad.add(f.id));
  const by = new Map(m.facts.map(f => [f.id, f]));
  for (const p of m.pairs) { const a = by.get(p.a), b = by.get(p.b); if (a && b && holds(a) && holds(b)) { bad.add(a.id); bad.add(b.id); } }
  return bad;
}
// The days on which something in view began or ended, as believed at t.
export function worldDays(m, t) {
  const n = new Map();
  for (const f of m.facts) for (const x of believed(f, t)) if (IN_WORLD.has(x.state)) for (const d of [x.a, x.b]) if (isFinite(d)) n.set(floorDay(d), (n.get(floorDay(d)) || 0) + 1);
  return [...n.entries()].sort((p, q) => p[0] - q[0]).map(([day, count]) => ({ day, count }));
}
// The links drawn at a point: asserted facts between two entities that hold there. Used by the canvas and by the browser test.
export function edgesAt(m, v, t) {
  return [...new Set(m.facts.filter(f => f.o && f.stance === "asserted" && at(f, v, t).holds).map(f => `${f.s}|${f.p}|${f.o}`))].sort();
}

// ---- the graph stage: fixed positions, so that scrubbing only fades things in and out --------------------
const LIGHT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const DARK = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"];
const SHAPES = ["circle", "square", "diamond", "triangle", "square", "diamond", "triangle", "circle"];
const isDark = () => matchMedia("(prefers-color-scheme: dark)").matches;
const short = (s, n = 24) => (s.length > n ? s.slice(0, n - 1) + "…" : s);
const GLYPH = { new: "+", gone: "−", redated: "~", conflict: "!" };

function shapePath(c, kind, x, y, r) {
  c.beginPath();
  if (kind === "square") { const s = r * 0.88; c.rect(x - s, y - s, 2 * s, 2 * s); }
  else if (kind === "diamond") { const s = r * 1.2; c.moveTo(x, y - s); c.lineTo(x + s, y); c.lineTo(x, y + s); c.lineTo(x - s, y); c.closePath(); }
  else if (kind === "triangle") { const s = r * 1.25; c.moveTo(x, y - s); c.lineTo(x + s * 0.95, y + s * 0.72); c.lineTo(x - s * 0.95, y + s * 0.72); c.closePath(); }
  else c.arc(x, y, r, 0, 6.2832);
}
const ShapeIcon = ({ slot, size = 11 }) => { const col = slot == null ? "var(--ink-3)" : (isDark() ? DARK : LIGHT)[slot], k = slot == null ? "circle" : SHAPES[slot], h = size / 2;
  return html`<svg width=${size} height=${size} viewBox="0 0 ${size} ${size}" aria-hidden="true" style="flex:none">${
    k === "square" ? html`<rect x="1" y="1" width=${size - 2} height=${size - 2} fill=${col}/>` : k === "diamond" ? html`<path d="M${h} 0L${size} ${h}L${h} ${size}L0 ${h}Z" fill=${col}/>`
    : k === "triangle" ? html`<path d="M${h} 0.5L${size} ${size - 1}L0 ${size - 1}Z" fill=${col}/>` : html`<circle cx=${h} cy=${h} r=${h - 0.5} fill=${col}/>`}</svg>`; };

// Positions come from every link the film ever holds, with a seeded generator: the same slice always lays out the same way.
function layout(m) {
  let seed = 1234567;
  const rnd = () => { seed |= 0; seed = (seed + 0x6d2b79f5) | 0; let t = Math.imul(seed ^ (seed >>> 15), 1 | seed); t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t; return ((t ^ (t >>> 14)) >>> 0) / 4294967296; };
  const nodes = [...m.nodes.values()].map(n => ({ ...n, r: 5 + Math.min(11, 2.2 * Math.sqrt(n.degree)), vx: 0, vy: 0 }));
  const byId = new Map(nodes.map(n => [n.id, n])), spread = 34 * Math.sqrt(nodes.length + 1);
  for (const n of nodes) { const a = rnd() * 6.2832, d = n.focus ? 0 : spread * (0.3 + 0.7 * rnd()); n.x = Math.cos(a) * d; n.y = Math.sin(a) * d; }
  const em = new Map();
  for (const f of m.facts) { if (!f.o || f.stance !== "asserted") continue; const k = `${f.s}|${f.p}|${f.o}`;
    (em.get(k) || em.set(k, { key: k, s: byId.get(f.s), t: byId.get(f.o), p: f.p, label: f.label, facts: [] }).get(k)).facts.push(f); }
  const edges = [...em.values()], pair = new Map();
  for (const e of edges) { const a = e.s.id < e.t.id ? e.s.id : e.t.id, b = a === e.s.id ? e.t.id : e.s.id, k = a + "|" + b; e.i = pair.get(k) || 0; pair.set(k, e.i + 1); e.pk = k; e.flip = a !== e.s.id; }
  for (const e of edges) e.off = (e.i - (pair.get(e.pk) - 1) / 2) * 22 * (e.flip ? -1 : 1);
  const links = [...new Map(edges.map(e => [e.pk, e])).values()];
  let alpha = 1;
  for (let it = 0; it < (nodes.length > 250 ? 160 : 320); it++) {
    for (let i = 0; i < nodes.length; i++) { const a = nodes[i];
      for (let j = i + 1; j < nodes.length; j++) { const b = nodes[j]; let dx = a.x - b.x, dy = a.y - b.y, d2 = dx * dx + dy * dy;
        if (d2 > 250000) continue; if (d2 < 1) { dx = rnd() - 0.5; dy = rnd() - 0.5; d2 = 1; }
        const f = (1500 + 90 * Math.min(40, a.degree + b.degree)) * alpha / d2; a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f; } }
    for (const e of links) { const dx = e.t.x - e.s.x, dy = e.t.y - e.s.y, d = Math.sqrt(dx * dx + dy * dy) || 1, L = (nodes.length < 45 ? 124 : 84) + e.s.r + e.t.r;
      const f = (d - L) / d * 0.15 * alpha / Math.sqrt(Math.min(e.s.degree, e.t.degree) || 1), fx = dx * f, fy = dy * f; e.s.vx += fx; e.s.vy += fy; e.t.vx -= fx; e.t.vy -= fy; }
    for (const a of nodes) { a.vx -= a.x * 0.014 * alpha; a.vy -= a.y * 0.014 * alpha; if (a.focus) { a.x = a.y = a.vx = a.vy = 0; continue; }
      a.vx *= 0.62; a.vy *= 0.62; a.x += Math.max(-30, Math.min(30, a.vx)); a.y += Math.max(-30, Math.min(30, a.vy)); }
    alpha *= 0.988;
  }
  return { nodes, edges, byId };
}

function stage(canvas, tip, on) {
  const c = canvas.getContext("2d"), calm = matchMedia("(prefers-reduced-motion: reduce)").matches;
  let nodes = [], edges = [], byId = new Map(), view = { x: 0, y: 0, k: 1 }, W = 0, H = 0, raf = 0, st = {}, slotOf = () => null, dead = false, moved = false, hover = null, sel = null;
  const theme = () => { const cs = getComputedStyle(canvas), v = n => cs.getPropertyValue(n).trim();
    st = { ink: v("--ink"), ink2: v("--ink-2"), ink3: v("--ink-3"), sheet: v("--sheet"), blue: v("--blue"), amber: v("--amber"), green: v("--green"), rose: v("--rose"), pal: isDark() ? DARK : LIGHT, font: v("--ui") || "sans-serif" }; };
  const HL = () => ({ new: st.green, gone: st.rose, redated: st.amber, conflict: st.rose });
  const rr = n => n.r / Math.max(0.55, Math.min(1, Math.sqrt(view.k)));
  const ctrl = e => { const mx = (e.s.x + e.t.x) / 2, my = (e.s.y + e.t.y) / 2, dx = e.t.x - e.s.x, dy = e.t.y - e.s.y, d = Math.sqrt(dx * dx + dy * dy) || 1; return [mx - dy / d * e.off * 2, my + dx / d * e.off * 2]; };
  const onCurve = (e, t, q) => { const u = 1 - t; return [u * u * e.s.x + 2 * u * t * q[0] + t * t * e.t.x, u * u * e.s.y + 2 * u * t * q[1] + t * t * e.t.y]; };

  let all = [];
  function setModel(m, slots) { slotOf = slots; const l = layout(m); nodes = l.nodes; edges = l.edges; byId = l.byId; all = nodes.concat(edges); for (const x of all) { x.al = 0; x.to = 0; x.hl = null; x.pulse = 0; } moved = false; sel = null; fit(true); }
  // frame: { edge: Map(key -> {on, hl}), node: Map(id -> {level: 0 | 0.25 | 1, hl}) }
  function setFrame(fr, instant) {
    for (const e of edges) { const s = fr.edge.get(e.key) || { on: false, hl: null }; e.to = s.on ? 1 : s.hl === "gone" ? 0.6 : 0; if (s.hl && s.hl !== e.hl) e.pulse = 1; e.hl = s.hl; e.note = s.note; }
    for (const n of nodes) { const s = fr.node.get(n.id) || { level: 0, hl: null }; n.to = s.level; if (s.hl && s.hl !== n.hl) n.pulse = 1; n.hl = s.hl; }
    if (instant || calm || edges.length > 1500) for (const x of all) { x.al = x.to; x.pulse = 0; }   // a very large slice changes at once: a fade would cost more frames than it is worth
    run();
  }
  function run() { if (raf || dead) return; const step = () => { raf = 0; if (dead) return; let busy = false;
      for (const x of all) { if (Math.abs(x.al - x.to) > 0.012) { x.al += (x.to - x.al) * 0.22; busy = true; } else x.al = x.to; if (x.pulse > 0.01) { x.pulse *= 0.93; busy = true; } else x.pulse = 0; }
      draw(); if (busy) raf = requestAnimationFrame(step); }; raf = requestAnimationFrame(step); }
  function fit(quiet) {
    if (!nodes.length || !W) return;
    let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
    for (const n of nodes) { x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r); x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r + 14); }
    const k = Math.min(nodes.length < 12 ? 1.05 : 1.5, (W - 110) / Math.max(1, x1 - x0), (H - 110) / Math.max(1, y1 - y0));
    view = { k, x: W / 2 - (x0 + x1) / 2 * k, y: H / 2 - (y0 + y1) / 2 * k };
    if (!quiet) { moved = false; draw(); }
  }
  function zoom(f, px = W / 2, py = H / 2) { const k = Math.max(0.08, Math.min(5, view.k * f)), r = k / view.k; view = { k, x: px - (px - view.x) * r, y: py - (py - view.y) * r }; moved = true; draw(); }

  function draw() {
    if (!W) return;
    const d = devicePixelRatio || 1, k = view.k, hl = HL(), z = Math.max(0.7, Math.sqrt(k));
    c.setTransform(d, 0, 0, d, 0, 0); c.clearRect(0, 0, W, H); c.translate(view.x, view.y); c.scale(k, k);
    const active = hover && hover.type === "node" ? hover.id : sel, lit = active ? new Set(edges.filter(e => e.al > 0.3 && (e.s.id === active || e.t.id === active)).flatMap(e => [e.s.id, e.t.id])) : null;
    const shownEdges = edges.filter(e => e.al > 0.02), labelAll = shownEdges.length <= 30 || k > 1.3, labels = [], badges = [];
    // settled, unmarked links go into one path: thousands of them cost one stroke
    const calmLine = new Path2D(), calmHead = new Path2D(), sArrow = 5.5 / z;
    for (const e of shownEdges) {
      const near = active && (e.s.id === active || e.t.id === active), col = e.hl ? hl[e.hl] : st.ink3, q = ctrl(e);
      if (!e.hl && !active && e.al > 0.98 && e.pulse === 0) {
        calmLine.moveTo(e.s.x, e.s.y); calmLine.quadraticCurveTo(q[0], q[1], e.t.x, e.t.y);
        const len = Math.hypot(e.t.x - e.s.x, e.t.y - e.s.y) || 1, t = Math.max(0.5, 1 - (rr(e.t) * 1.25 + 3) / len), p = onCurve(e, t, q), p0 = onCurve(e, t - 0.04, q), a = Math.atan2(p[1] - p0[1], p[0] - p0[0]);
        calmHead.moveTo(p[0], p[1]); calmHead.lineTo(p[0] - sArrow * Math.cos(a - 0.45), p[1] - sArrow * Math.sin(a - 0.45)); calmHead.lineTo(p[0] - sArrow * Math.cos(a + 0.45), p[1] - sArrow * Math.sin(a + 0.45)); calmHead.closePath();
        if (labelAll) labels.push([e, onCurve(e, 0.56, q)]);
        continue;
      }
      c.globalAlpha = e.al * (active && !near && !e.hl ? 0.22 : e.hl || near ? 0.95 : 0.55);
      if (e.pulse > 0.02) { c.save(); c.globalAlpha = e.pulse * 0.35; c.strokeStyle = col; c.lineWidth = (4 + 12 * (1 - e.pulse)) / z; c.beginPath(); c.moveTo(e.s.x, e.s.y); c.quadraticCurveTo(q[0], q[1], e.t.x, e.t.y); c.stroke(); c.restore(); }
      c.strokeStyle = col; c.lineWidth = (e.hl ? 2.6 : 1.3) / z; c.setLineDash(e.hl === "gone" ? [5 / k, 4 / k] : []);
      c.beginPath(); c.moveTo(e.s.x, e.s.y); c.quadraticCurveTo(q[0], q[1], e.t.x, e.t.y); c.stroke(); c.setLineDash([]);
      const len = Math.hypot(e.t.x - e.s.x, e.t.y - e.s.y) || 1, t = Math.max(0.5, 1 - (rr(e.t) * 1.25 + 3) / len), p = onCurve(e, t, q), p0 = onCurve(e, t - 0.04, q), a = Math.atan2(p[1] - p0[1], p[0] - p0[0]), s = 5.5 / z;
      c.fillStyle = col; c.beginPath(); c.moveTo(p[0], p[1]); c.lineTo(p[0] - s * Math.cos(a - 0.45), p[1] - s * Math.sin(a - 0.45)); c.lineTo(p[0] - s * Math.cos(a + 0.45), p[1] - s * Math.sin(a + 0.45)); c.closePath(); c.fill();
      if (e.hl || near || (labelAll && !active)) labels.push([e, onCurve(e, 0.56, q)]);
      if (e.hl) badges.push([e, onCurve(e, 0.3, q)]);
    }
    c.globalAlpha = 0.55; c.strokeStyle = c.fillStyle = st.ink3; c.lineWidth = 1.3 / z; c.stroke(calmLine); c.fill(calmHead);
    const fs = 11 / k; c.font = `${fs}px ${st.font}`; c.textAlign = "center"; c.textBaseline = "middle";
    for (const [e, p] of labels) { const text = e.label, w = c.measureText(text).width + 6 / k;
      c.globalAlpha = 0.88 * e.al; c.fillStyle = st.sheet; c.fillRect(p[0] - w / 2, p[1] - fs * 0.7, w, fs * 1.4); c.globalAlpha = e.al; c.fillStyle = e.hl ? hl[e.hl] : st.ink2; c.fillText(text, p[0], p[1]); }
    for (const [e, p] of badges) { const r = 7.5 / z; c.globalAlpha = Math.min(1, e.al + 0.3); c.beginPath(); c.arc(p[0], p[1], r, 0, 6.2832); c.fillStyle = hl[e.hl]; c.fill(); c.lineWidth = 1.5 / z; c.strokeStyle = st.sheet; c.stroke();
      c.fillStyle = st.sheet; c.font = `700 ${12 / z}px ${st.font}`; c.fillText(GLYPH[e.hl], p[0], p[1] + 0.5 / z); }
    for (const n of nodes) {
      if (n.al < 0.02) continue;
      const slot = slotOf(n.class_id), dim = active && n.id !== active && !lit.has(n.id), R = rr(n);
      c.globalAlpha = n.al * (dim ? 0.45 : 1);
      if (n.pulse > 0.02 && n.hl) { c.save(); c.globalAlpha = n.pulse * 0.4; c.beginPath(); c.arc(n.x, n.y, R * 1.3 + (4 + 16 * (1 - n.pulse)) / z, 0, 6.2832); c.fillStyle = hl[n.hl]; c.fill(); c.restore(); }
      shapePath(c, slot == null ? "circle" : SHAPES[slot], n.x, n.y, R);
      c.fillStyle = slot == null ? st.ink3 : st.pal[slot]; c.fill(); c.lineWidth = 2 / Math.max(1, k); c.strokeStyle = st.sheet; c.stroke();
      if (n.hl) { c.beginPath(); c.arc(n.x, n.y, R * 1.3 + 3 / k, 0, 6.2832); c.lineWidth = 2 / z; c.strokeStyle = hl[n.hl]; c.setLineDash(n.hl === "gone" ? [3 / k, 3 / k] : []); c.stroke(); c.setLineDash([]); }
      if (n.focus || n.id === sel) { c.beginPath(); c.arc(n.x, n.y, R * 1.3 + (n.hl ? 6.5 : 3) / k, 0, 6.2832); c.lineWidth = (n.id === sel ? 2.5 : 1.5) / z; c.strokeStyle = n.id === sel ? st.blue : st.ink; c.stroke(); }
    }
    const order = [...nodes].filter(n => n.al > 0.5).sort((a, b) => ((b.id === active) - (a.id === active)) || (!!b.hl - !!a.hl) || (b.focus - a.focus) || (b.degree - a.degree));
    const cap = k < 0.3 ? 14 : k < 0.5 ? 40 : k < 0.8 ? 90 : 1e9, boxes = [], lf = 12 / k; c.textBaseline = "top";
    let drawn = 0;
    for (const n of order) {
      const must = n.id === active || n.id === sel || n.hl;
      if (!must && (drawn >= cap || (active && !lit.has(n.id)))) continue;
      const text = short(n.name); c.font = `${n.focus || must ? 600 : 400} ${lf}px ${st.font}`;
      const w = c.measureText(text).width, x = n.x - w / 2, y = n.y + rr(n) * 1.25 + (n.hl ? 6 : 3) / k, box = [x - 2 / k, y, x + w + 2 / k, y + lf * 1.15];
      if (!must && boxes.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) continue;
      boxes.push(box); drawn++;
      c.globalAlpha = n.al; c.lineWidth = 3 / k; c.strokeStyle = st.sheet; c.lineJoin = "round"; c.strokeText(text, n.x, y); c.fillStyle = st.ink; c.fillText(text, n.x, y);
    }
    c.globalAlpha = 1;
  }

  const world = (px, py) => [(px - view.x) / view.k, (py - view.y) / view.k];
  function hit(px, py) {
    const [x, y] = world(px, py), pad = 4 / view.k;
    for (let i = nodes.length - 1; i >= 0; i--) { const n = nodes[i]; if (n.al > 0.1 && (n.x - x) ** 2 + (n.y - y) ** 2 <= (rr(n) * 1.2 + pad) ** 2) return { type: "node", id: n.id, n }; }
    let best = null, bd = (6 / view.k) ** 2;
    for (const e of edges) { if (e.al < 0.1) continue; const q = ctrl(e); for (let t = 0.1; t <= 0.9; t += 0.1) { const p = onCurve(e, t, q), d = (p[0] - x) ** 2 + (p[1] - y) ** 2; if (d < bd) { bd = d; best = { type: "edge", id: e.key, e }; } } }
    return best;
  }
  function showTip(h, px, py) {
    if (!h) { tip.hidden = true; return; }
    tip.textContent = "";
    const b = document.createElement("b"), s = document.createElement("span");
    if (h.type === "node") { b.textContent = h.n.name; s.textContent = `${h.n.class || "no class"}${h.n.al < 0.5 ? " · nothing links it at this point" : ""}. Click for its story.`; }
    else { b.textContent = `${h.e.s.name} · ${h.e.label} · ${h.e.t.name}`; s.textContent = h.e.note ? h.e.note() : ""; }
    tip.append(b, s); tip.hidden = false;
    tip.style.left = Math.max(4, Math.min(W - tip.offsetWidth - 6, px + 14)) + "px"; tip.style.top = Math.max(4, py - tip.offsetHeight - 10) + "px";
  }
  let drag = null;
  const pos = e => { const r = canvas.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
  const down = e => { const [px, py] = pos(e); canvas.setPointerCapture(e.pointerId); drag = { px, py, far: false, h: hit(px, py) }; };
  const move = e => { const [px, py] = pos(e);
    if (drag) { const dx = px - drag.px, dy = py - drag.py; if (!drag.far && dx * dx + dy * dy < 16) return; drag.far = true; tip.hidden = true; view.x += dx; view.y += dy; drag.px = px; drag.py = py; moved = true; draw(); return; }
    const h = hit(px, py), was = hover; hover = h ? { type: h.type, id: h.id } : null; canvas.style.cursor = h ? "pointer" : "grab";
    if ((was && was.id) !== (hover && hover.id)) draw(); showTip(h, px, py); };
  const up = () => { if (!drag) return; const d = drag; drag = null; if (!d.far) on.select(d.h && d.h.type === "node" ? d.h.id : d.h && d.h.type === "edge" ? d.h.e.s.id : null); };
  const dbl = e => { const h = hit(...pos(e)); if (h && h.type === "node") on.focus(h.id); };
  const wheel = e => { if (!e.ctrlKey && !e.metaKey) return; e.preventDefault(); zoom(Math.exp(-e.deltaY * 0.004), ...pos(e)); };   // a plain wheel scrolls the page: the story is below
  const leave = () => { if (hover) { hover = null; draw(); } tip.hidden = true; };
  canvas.addEventListener("pointerdown", down); canvas.addEventListener("pointermove", move); canvas.addEventListener("pointerup", up); canvas.addEventListener("pointercancel", up);
  canvas.addEventListener("dblclick", dbl); canvas.addEventListener("wheel", wheel, { passive: false }); canvas.addEventListener("pointerleave", leave);
  const resize = () => { const r = canvas.getBoundingClientRect(), d = devicePixelRatio || 1; if (!r.width) return; W = r.width; H = r.height; canvas.width = Math.round(W * d); canvas.height = Math.round(H * d); if (!moved) fit(true); draw(); };
  const ro = new ResizeObserver(resize); ro.observe(canvas);
  const mq = matchMedia("(prefers-color-scheme: dark)"), retheme = () => { theme(); draw(); }; mq.addEventListener("change", retheme);
  theme(); resize();
  // For the browser test: where a node is on screen, and what is drawn.
  canvas.__stage = { at: id => { const n = byId.get(id), r = canvas.getBoundingClientRect(); return n ? [r.left + view.x + n.x * view.k, r.top + view.y + n.y * view.k] : null; },
    drawn: () => ({ edges: edges.filter(e => e.to === 1).map(e => e.key).sort(), marked: edges.filter(e => e.hl).map(e => [e.key, e.hl]), nodes: nodes.filter(n => n.to === 1).map(n => n.id) }) };
  return { setModel, setFrame, fit: () => fit(), zoom, select: id => { sel = id; draw(); }, destroy: () => { dead = true; cancelAnimationFrame(raf); ro.disconnect(); mq.removeEventListener("change", retheme); } };
}

// ---- one slider track ---------------------------------------------------------------------------------
// A rail with marks on it and a handle. `marks` are the places worth stopping at; `snap` rounds a dragged value.
function Track({ lo, hi, value, onChange, marks, ticks, snap, flag, pin, label, valuetext, keyStep, cls }) {
  const box = useRef(), [w, setW] = useState(600), drag = useRef(false);
  useEffect(() => { const f = () => box.current && setW(Math.max(240, box.current.clientWidth)); f(); const ro = new ResizeObserver(f); ro.observe(box.current); return () => ro.disconnect(); }, []);
  const L = 12, R = 12, x = v => L + (v - lo) / Math.max(1, hi - lo) * (w - L - R), inv = px => lo + (px - L) / (w - L - R) * (hi - lo);
  const set = e => { const r = box.current.getBoundingClientRect(); onChange(Math.max(lo, Math.min(hi, snap(inv(e.clientX - r.left))))); };
  const keys = e => { const d = { ArrowLeft: -1, ArrowRight: 1, ArrowDown: -1, ArrowUp: 1, PageDown: -10, PageUp: 10 }[e.key];
    if (d) { e.preventDefault(); e.stopPropagation(); onChange(Math.max(lo, Math.min(hi, keyStep(value, d * (e.shiftKey ? 7 : 1))))); }
    else if (e.key === "Home") { e.preventDefault(); onChange(lo); } else if (e.key === "End") { e.preventDefault(); onChange(hi); } };
  const hx = x(value), text = flag(value), fw = text.length * 6.7 + 14, fx = Math.max(2, Math.min(w - fw - 2, hx - fw / 2));
  return html`<div class="tl-track ${cls}" ref=${box}>
    <svg width=${w} height="58" onPointerDown=${e => { drag.current = true; e.currentTarget.setPointerCapture(e.pointerId); set(e); }} onPointerMove=${e => drag.current && set(e)}
      onPointerUp=${() => { drag.current = false; }} onPointerCancel=${() => { drag.current = false; }}>
      <line class="rail" x1=${L} x2=${w - R} y1="36" y2="36"/><line class="rail done" x1=${L} x2=${hx} y1="36" y2="36"/>
      ${ticks.map(t => html`<g><line class="tick" x1=${x(t.v)} x2=${x(t.v)} y1="36" y2="41"/><text class="ticklabel" x=${x(t.v)} y="53" text-anchor=${t.anchor || "middle"}>${t.label}</text></g>`)}
      ${marks.map(m => html`<g class="mark ${m.cls || ""} ${m.v <= value ? "past" : ""}"><line x1=${x(m.v)} x2=${x(m.v)} y1=${35 - m.h} y2="35"/>${m.dot && html`<circle cx=${x(m.v)} cy=${33 - m.h} r="2.6"/>`}
        <rect x=${x(m.v) - 4} y="18" width="8" height="24" fill="transparent"><title>${m.title}</title></rect></g>`)}
      ${pin != null && html`<g class="pin"><path d="M${x(pin) - 4} 42L${x(pin) + 4} 42L${x(pin)} 37Z"/><title>The pinned point</title></g>`}
      <g class="handle" tabindex="0" role="slider" aria-label=${label} aria-valuemin=${lo} aria-valuemax=${hi} aria-valuenow=${value} aria-valuetext=${valuetext} onKeyDown=${keys}>
        <line x1=${hx} x2=${hx} y1="17" y2="44"/><circle cx=${hx} cy="36" r="6.5"/>
        <rect class="flag" x=${fx} y="0" width=${fw} height="17" rx="3"/><text class="flagtext" x=${fx + fw / 2} y="12.5" text-anchor="middle">${text}</text></g>
    </svg></div>`;
}
const Icon = ({ d }) => html`<svg width="12" height="12" viewBox="0 0 12 12" aria-hidden="true"><path d=${d} fill="currentColor"/></svg>`;
const PREV = "M9.5 1.5v9L3.5 6zM2 1.5h1.5v9H2z", NEXT = "M2.5 1.5v9l6-4.5zM8.5 1.5H10v9H8.5z", PLAY = "M3 1.2v9.6L10.5 6z", PAUSE = "M2.5 1.5h2.6v9H2.5zM6.9 1.5h2.6v9H6.9z";
function Transport({ playing, onPlay, onPrev, onNext, what }) {
  return html`<span class="tl-transport"><button class="btn sm" onClick=${onPrev} aria-label=${`Previous ${what}`} title=${`Previous ${what}`}><${Icon} d=${PREV}/></button>
    <button class="btn sm ${playing ? "primary" : ""}" onClick=${onPlay} aria-label=${playing ? "Pause" : `Play through every ${what}`} title=${playing ? "Pause" : `Play through every ${what}`}><${Icon} d=${playing ? PAUSE : PLAY}/></button>
    <button class="btn sm" onClick=${onNext} aria-label=${`Next ${what}`} title=${`Next ${what}`}><${Icon} d=${NEXT}/></button></span>`;
}
function monthTicks(lo, hi, max) {
  const out = [], d = new Date(lo); d.setUTCDate(1); d.setUTCHours(0, 0, 0, 0);
  const months = Math.max(1, Math.round((hi - lo) / DAY / 30)), step = Math.max(1, Math.ceil(months / max));
  for (let i = 0; i < 600 && d.getTime() <= hi; i++) { if (d.getTime() >= lo) out.push({ v: d.getTime(), label: d.toLocaleDateString([], { month: "short", year: d.getUTCMonth() === 0 || !out.length ? "numeric" : undefined, timeZone: "UTC" }), anchor: !out.length && d.getTime() - lo < (hi - lo) * 0.04 ? "start" : "middle" }); d.setUTCMonth(d.getUTCMonth() + step); }
  return out;
}
const TALLY = [["learned", "learned"], ["denied", "denied"], ["ended", "ended"], ["redated", "re-dated"], ["withdrawn", "withdrawn"], ["edited", "edited"], ["held", "held back"]];
const tallyText = s => TALLY.filter(([k]) => s.tally[k]).map(([k, l]) => `${s.tally[k]} ${l}`).join(", ");
const stepName = (m, k) => (k <= 0 ? "before the first source" : k >= m.steps.length ? "everything known now" : `step ${k} of ${m.steps.length}`);

// ---- what changed --------------------------------------------------------------------------------------
const KIND = { conflict: ["!", "Cannot both be true"], new: ["+", "Appeared"], denied: ["×", "Denied"], gone: ["−", "Went away"], redated: ["~", "Dates corrected"], elsewhere: ["·", "Learned about another time"] };
const WHO = { human: "a person", agent: "the agents", seed: "the seed data", system: "the system" };
function ChangeItem({ c, tx, onPick, onDay }) {
  const v = c.ver, p = c.prev, by = v && tx ? (v.who === "human" ? v.by : WHO[v.who] || v.who) : null;
  let detail;
  if (c.kind === "redated") detail = html`true <s>${fmtSpan(p.a, p.b)}</s> <b>${fmtSpan(v.a, v.b)}</b>`;
  else if (c.kind === "gone") detail = c.why === "withdrawn" ? html`${v.state === "merged" ? "merged into another fact" : v.state === "retracted" ? "withdrawn: its source was removed" : "rejected"}`
    : c.why === "redated" ? (p.a === v.a && p.b === Infinity ? html`we learned that it ended: true <b>${fmtSpan(v.a, v.b)}</b>` : html`its dates were corrected to <b>${fmtSpan(v.a, v.b)}</b>`) : html`was true ${fmtSpan(p.a, p.b)}`;
  else detail = html`${c.kind === "denied" ? "said not to hold" : "true"} ${fmtSpan(v.a, v.b)}${v.phrase ? html` <span class="faint">(“${v.phrase}”)</span>` : ""}`;
  return html`<li class="tl-change ${c.kind}">
    <span class="tl-badge ${c.kind}" aria-hidden="true">${KIND[c.kind][0]}</span>
    <div><button class="plain" onClick=${() => onPick(c.f)} title="Show its story">${c.text}</button>
      <div class="small dim">${detail}${by && c.kind !== "elsewhere" ? html` · by ${by}` : ""}${v && v.who === "human" && tx && v.why && v.why.length > 8 ? html` · “${v.why}”` : ""}</div>
      ${c.kind === "elsewhere" && isFinite(v.a) && html`<button class="btn sm quiet" style="margin:2px 0 0 -7px" onClick=${() => onDay(v.a)}>Go to ${fmtDay(v.a)}</button>`}</div></li>`;
}
function Changes({ m, list, bad, cmp, k, v, onPick, onDay }) {
  const tx = cmp.axis !== "valid", step = cmp.axis === "tx" && k > 0 ? m.steps[k - 1] : null;
  const groups = ["new", "denied", "gone", "redated", "elsewhere"].map(kind => [kind, list.filter(c => c.kind === kind)]).filter(g => g[1].length);
  const clash = m.facts.filter(f => bad.has(f.id));
  return html`<aside class="panel tl-side" aria-label="What changed" aria-live="polite">
    <header><h2>What changed</h2><span class="count faint">${list.length || ""}</span></header>
    <div class="tl-why">
      ${cmp.axis === "pin" ? html`<b>Since the pinned point</b><span class="small dim">From ${fmtDay(cmp.A.v)}, ${stepName(m, cmp.pinK)}, to ${fmtDay(v)}, ${stepName(m, k)}.</span>`
      : cmp.axis === "tx" ? (step ? html`<b>${step.label}</b><span class="small dim">Step ${k} of ${m.steps.length} · ${fmtClock(step.at)}${step.why.filter(w => w.length > 8).length ? html` · “${step.why.filter(w => w.length > 8)[0]}”` : ""}</span>
          ${step.sources.length > 0 && html`<span class="small">${step.sources.map(s => s.gone ? html`<span class="faint">${s.title}</span>` : html`<a class="tl-src" href=${href("sources", s.id)} title="Open this source">${s.title}${s.date ? `, dated ${fmtDay(dms(s.date))}` : ""}</a>`)}</span>`}`
          : html`<b>Before the first source</b><span class="small dim">Nothing is known yet. Press play to watch the knowledge arrive.</span>`)
      : cmp.day != null ? html`<b>The world on ${fmtDay(v)}</b><span class="small dim">${cmp.day === v ? "What began or ended on this day" : `Nothing changed on this day. The latest change before it was on ${fmtDay(cmp.day)}`}, as far as we ${k >= m.steps.length ? "know" : "knew at " + stepName(m, k)}.</span>`
        : html`<b>The world on ${fmtDay(v)}</b><span class="small dim">Nothing in view has begun yet on this day.</span>`}
    </div>
    ${clash.length > 0 && html`<h3 class="tl-group conflict">${KIND.conflict[1]} <span class="n">${clash.length}</span></h3><ul class="tl-list">${clash.map(f => html`<li class="tl-change conflict"><span class="tl-badge conflict" aria-hidden="true">!</span>
      <div><button class="plain" onClick=${() => onPick(f)}>${tripleOf(m, f)}</button><div class="small dim">${f.stance !== "asserted" ? "a denial that holds together with what it denies" : at(f, v, txOf(m, k)).ver.state === "pending" ? "held back for review: another source says otherwise about this day" : "another statement says otherwise about this day"}</div></div></li>`)}</ul>`}
    ${groups.map(([kind, items]) => html`<h3 class="tl-group ${kind}">${cmp.axis === "valid" && kind === "new" ? "Began" : cmp.axis === "valid" && kind === "gone" ? "Ended" : cmp.axis === "tx" && kind === "new" ? "Learned" : cmp.axis === "tx" && kind === "gone" ? "No longer true on this day" : KIND[kind][1]} <span class="n">${items.length}</span></h3>
      <ul class="tl-list">${items.slice(0, 60).map(c => html`<${ChangeItem} c=${c} tx=${tx} onPick=${onPick} onDay=${onDay} key=${c.f.id}/>`)}${items.length > 60 && html`<li class="small faint">and ${items.length - 60} more</li>`}</ul>`)}
    ${!list.length && !clash.length && (step || cmp.axis !== "tx") && html`<p class="tl-none small dim">${cmp.axis === "pin" ? "Nothing in view differs between the two points." : cmp.axis === "tx" ? "This step changed nothing that is drawn here." : "No change to show."}</p>`}
  </aside>`;
}

// ---- the story of one entity: its facts along the days of the world, as believed at the chosen moment -----
function Story({ m, id, v, t, cmp, bad, onDay, onFocus, focused }) {
  const box = useRef(), [w, setW] = useState(900), [pick, setPick] = useState(null), drag = useRef(false);
  useEffect(() => { const f = () => box.current && setW(Math.max(420, box.current.clientWidth - 28)); f(); const ro = new ResizeObserver(f); ro.observe(box.current); return () => ro.disconnect(); }, []);
  const node = m.nodes.get(id);
  const lanes = useMemo(() => {
    const by = new Map();
    for (const f of m.of.get(id) || []) {
      const inverse = f.o === id && f.s !== id, key = f.p + (inverse ? "~" : ""), s = at(f, v, t), old = cmp.A && cmp.axis !== "valid" ? at(f, cmp.A.v, cmp.A.t) : null;
      const lane = by.get(key) || by.set(key, { key, label: f.label, inverse, bars: [] }).get(key);
      const value = inverse ? m.name(f.s) : f.o ? m.name(f.o) : String(f.value ?? "");
      for (const x of s.all) lane.bars.push({ f, x, value, neg: f.stance !== "asserted", ghost: null });
      if (old && old.known && !old.out) {   // what we believed before: drawn as an outline when it differs
        if (s.out || !s.known) for (const x of old.all) lane.bars.push({ f, x, value, neg: f.stance !== "asserted", gone: true });
        else if (old.ver && s.ver && (old.ver.a !== s.ver.a || old.ver.b !== s.ver.b)) { const b = lane.bars.find(q => q.f === f && q.x === s.ver); if (b) b.ghost = old.ver; }
      }
      if (old && !old.known && s.known) lane.bars.filter(q => q.f === f).forEach(q => { q.fresh = true; });
    }
    return [...by.values()].filter(l => l.bars.length).sort((a, b) => a.inverse - b.inverse || a.label.localeCompare(b.label));
  }, [m, id, v, t, cmp.A && cmp.A.v, cmp.A && cmp.A.t, cmp.axis]);
  const L = 168, R = 14, row = 26, x = d => L + (Math.max(m.lo, Math.min(m.hi, d)) - m.lo) / (m.hi - m.lo) * (w - L - R);
  let y = 24; const rows = [];
  for (const l of lanes) { const tracks = [];
    for (const b of l.bars.sort((p, q) => p.x.a - q.x.a)) { let i = tracks.findIndex(end => end <= b.x.a); if (i < 0) { i = tracks.length; tracks.push(0); } tracks[i] = b.x.b; b.k = i; }
    rows.push({ l, y, n: tracks.length }); y += tracks.length * row + 8; }
  const set = e => { const r = e.currentTarget.getBoundingClientRect(), px = e.clientX - r.left; if (px >= L - 4) onDay(floorDay(m.lo + (px - L) / (w - L - R) * (m.hi - m.lo))); };
  const total = (m.of.get(id) || []).length, known = lanes.reduce((n, l) => n + new Set(l.bars.filter(b => !b.gone).map(b => b.f.id)).size, 0);
  return html`<section class="panel tl-story" ref=${box} aria-label=${`Story of ${node.name}`}>
    <header><h2>${node.name}</h2><span class="tag class">${node.class || "no class"}</span>
      <span class="small dim">${known === total ? plural(total, "fact") : `${known} of ${plural(total, "fact")} known at this moment`} · bars show when each was true</span><span class="grow"></span>
      ${!focused && html`<button class="btn sm" onClick=${() => onFocus(id)}>Focus the timeline on it</button>`}<a class="btn sm quiet" href=${href("entities", id)}>Open its page</a></header>
    ${!lanes.length ? html`<div class="empty"><b>Nothing known yet</b>At this moment of knowledge no fact about ${node.name} had been read. Drag “What we knew” to the right.</div>` : html`<div class="tl-lanes">
      <svg width=${w} height=${y + 8} role="img" aria-label="Facts along the days of the world" onPointerDown=${e => { if (e.target.closest(".bar")) return; drag.current = true; e.currentTarget.setPointerCapture(e.pointerId); set(e); }}
        onPointerMove=${e => drag.current && set(e)} onPointerUp=${() => { drag.current = false; }}>
        ${monthTicks(m.lo, m.hi, Math.floor(w / 100)).map(k => html`<g><line x1=${x(k.v)} x2=${x(k.v)} y1="18" y2=${y} class="grid"/><text x=${x(k.v) + 3} y="12" class="ticklabel">${k.label}</text></g>`)}
        ${rows.map(({ l, y: ry, n }) => html`<g><text x="0" y=${ry + 16} class="lane"><title>${l.label}${l.inverse ? " (pointing here)" : ""}</title>${(l.inverse ? "← " : "") + short(l.label, 22)}</text>
          <line x1=${L} x2=${w - R} y1=${ry + n * row + 3} y2=${ry + n * row + 3} class="rule"/>
          ${l.bars.map(b => { const x1 = x(b.x.a), x2 = x(b.x.b), bw = Math.max(4, x2 - x1), by = ry + b.k * row, here = b.x.a <= v && v < b.x.b && !b.gone, room = Math.floor((bw - 12) / 6.7);
            const cls = b.gone ? "gone" : b.neg ? "neg" : b.x.state === "pending" ? "held" : here ? "here" : "other";
            return html`<g class="bar ${cls} ${b.fresh ? "fresh" : ""} ${here && bad.has(b.f.id) ? "clash" : ""}" tabindex="0" role="button" onClick=${() => setPick(b.f)} onKeyDown=${e => e.key === "Enter" && setPick(b.f)}>
              <title>${b.neg ? "Not: " : ""}${b.value}, ${fmtSpan(b.x.a, b.x.b)}${b.x.state === "pending" ? ". Held back: it disagrees with another statement and waits for review." : ""}${b.gone ? ". No longer believed." : ""}${b.ghost ? `. Before this step we believed ${fmtSpan(b.ghost.a, b.ghost.b)}.` : ""} Select for every belief we held about it.</title>
              ${b.ghost && html`<rect class="ghost" x=${x(b.ghost.a)} y=${by + 1} width=${Math.max(4, x(b.ghost.b) - x(b.ghost.a))} height=${row - 4} rx="3"/>`}
              <rect x=${x1} y=${by + 3} width=${bw} height=${row - 8} rx="3"/>
              ${!isFinite(b.x.b) && html`<path class="open" d="M${x2 - 7} ${by + 6}l4 ${(row - 14) / 2}l-4 ${(row - 14) / 2}"/>`}
              ${room >= 3 && html`<text x=${x1 + 6} y=${by + 16}>${short(b.value, room)}</text>`}
              ${b.x.locked && html`<circle class="lockdot" cx=${x1 + bw - (isFinite(b.x.b) ? 6 : 14)} cy=${by + row / 2 - 1} r="2.5"/>`}</g>`; })}</g>`)}
        ${m.today >= m.lo && m.today <= m.hi && html`<g><line class="today" x1=${x(m.today)} x2=${x(m.today)} y1="16" y2=${y}/></g>`}
        <g class="cursor"><line x1=${x(v)} x2=${x(v)} y1="14" y2=${y + 2}/><path d="M${x(v) - 5} 8h10l-5 7z"/></g>
      </svg>
      <div class="tl-key small"><span class="k here"></span>true on the chosen day<span class="k other"></span>true at another time<span class="k held"></span>held back for review<span class="k neg"></span>denied<span class="k gone"></span>no longer believed
        <span class="k ghost"></span>what we believed before this step<span class="lockdot-k"></span>dates set by a person<span class="grow"></span><span class="faint">Click the chart to move the day. Click a bar for its history.</span></div>
    </div>`}
    ${pick && html`<${FactHistory} id=${pick.id} onClose=${() => setPick(null)}/>`}
  </section>`;
}

// ---- the screen ----------------------------------------------------------------------------------------
export function TimelineView({ id, query, graph }) {
  const state = useData(() => api("/temporal/film", { params: { focus: id || "", limit: query.limit || 150 } }), [id, query.limit]);
  const m = useMemo(() => (state.data ? prepare(state.data) : null), [state.data]);
  return html`<div class="tl-page">
    <div class="page-head"><div><h1>Timeline</h1><p class="lede">Every fact has two dates: when it was true in the world, and when we found out. Move either one and watch the graph change. Corrections, denials and contradictions are marked as they happen.</p></div>
      <span class="grow"></span>
      ${m && m.film.focus ? html`<span class="chip">${m.film.focus.name}<button aria-label="Back to the whole graph" title="Back to the whole graph" onClick=${() => go("timeline")}>×</button></span>` : null}
      <span style="width:230px"><${EntityPicker} value=${null} placeholder="Follow one entity" onPick=${e => e && go("timeline", e.id)}/></span></div>
    ${state.error && !m ? html`<div class="panel empty err"><b>Could not load the timeline</b>${state.error.message}</div>` : !m ? html`<div class="empty">Loading every version of the facts in view</div>`
      : !m.facts.length ? html`<div class="panel empty"><b>Nothing to play back yet</b>No fact has been extracted${m.film.focus ? " about this entity" : ""}. Add a source on the Sources page, or run the agents from the overview.</div>`
      : html`<${Player} m=${m} query=${query} graph=${graph} key=${(m.film.focus ? m.film.focus.id : "all") + m.film.now}/>`}
  </div>`;
}

function Player({ m, query, graph }) {
  const n = m.steps.length, focus = m.film.focus;
  const kOf = at_ => { if (!at_) return n; let k = 0; for (let i = 0; i < n; i++) if (m.steps[i].at <= at_) k = i + 1; return k; };
  const init = useMemo(() => { const tv = timeView.get(), on = query.on || tv.valid_at, known = query.known || tv.tx_at;
    return { v: on && dms(on) ? Math.max(m.lo, Math.min(m.hi, floorDay(dms(on)))) : m.today, k: known ? kOf(known.endsWith("Z") ? known.slice(0, -1) + "999+00:00" : known) : n }; }, []);
  const [v, setV] = useState(init.v), [k, setK] = useState(init.k), [axis, setAxis] = useState("tx"), [pin, setPin] = useState(null), [playing, setPlaying] = useState(null), [sel, setSel] = useState(focus ? focus.id : null);
  const t = txOf(m, k);
  const days = useMemo(() => worldDays(m, t), [m, t]);
  const moveV = x => { setV(x); setAxis("valid"); }, moveK = x => { setK(x); setAxis("tx"); };
  const dayStep = dir => { const d = dir > 0 ? days.find(x => x.day > v) : [...days].reverse().find(x => x.day < v); return d ? d.day : dir > 0 ? (v < m.today ? m.today : v) : v; };

  // what the highlights compare with: a pinned point, the step before, or the day before the latest change in the world
  const cmp = useMemo(() => {
    if (pin) return { axis: "pin", A: { v: pin.v, t: txOf(m, pin.k) }, pinK: pin.k };
    if (axis === "tx") return { axis, A: k > 0 ? { v, t: txOf(m, k - 1) } : null };
    const last = [...days].reverse().find(x => x.day <= v);
    return { axis, A: last ? { v: last.day - DAY, t } : null, day: last ? last.day : null };
  }, [m, v, k, axis, pin, days]);
  const list = useMemo(() => (cmp.A ? changes(m, cmp.A, { v, t }) : []), [m, cmp, v, t]);
  const bad = useMemo(() => conflicts(m, v, t), [m, v, t]);

  // the frame the canvas draws
  const frame = useMemo(() => {
    const edge = new Map(), node = new Map(), mark = new Map(list.filter(c => c.here || c.kind === "redated").map(c => [c.f.id, c]));
    const rank = { conflict: 4, new: 3, gone: 2, redated: 1 }, up = (cur, hl) => (!cur || (rank[hl] || 0) > (rank[cur] || 0) ? hl : cur);
    for (const nd of m.nodes.values()) node.set(nd.id, { level: t == null || (nd.known_from && nd.known_from <= t) ? 0.22 : 0, hl: null });
    for (const f of m.facts) {
      const s = at(f, v, t), c = mark.get(f.id), hl = bad.has(f.id) ? "conflict" : c && ["new", "gone", "redated"].includes(c.kind) && (c.kind !== "redated" || s.holds) ? c.kind : null;
      if (f.stance !== "asserted") { if (c && c.kind === "denied") { const q = node.get(f.s); q.hl = up(q.hl, "gone"); } continue; }
      if (f.o) { const key = `${f.s}|${f.p}|${f.o}`, e = edge.get(key) || edge.set(key, { on: false, hl: null, note: null }).get(key);
        if (s.holds) { e.on = true; e.note = () => `true ${fmtSpan(s.ver.a, s.ver.b)}`; node.get(f.s).level = 1; node.get(f.o).level = 1; }
        if (hl) { e.hl = up(e.hl, hl); if (hl === "gone") { node.get(f.s).level = Math.max(node.get(f.s).level, 0.6); node.get(f.o).level = Math.max(node.get(f.o).level, 0.6); e.note = () => (c.why === "withdrawn" ? "withdrawn" : c.why === "redated" ? "its dates were corrected" : `ended ${isFinite(c.prev.b) ? fmtDay(c.prev.b) : ""}`); }
          else if (hl === "redated") e.note = () => `dates corrected to ${fmtSpan(s.ver.a, s.ver.b)}`; }
      } else { const q = node.get(f.s); if (s.holds) q.level = 1; if (hl) q.hl = up(q.hl, hl === "new" || hl === "gone" ? "redated" : hl); }
    }
    for (const e of edge.values()) if (e.on && e.hl === "gone") e.hl = null;   // another fact still says it
    return { edge, node };
  }, [m, v, t, list, bad]);

  const canvas = useRef(), tip = useRef(), eng = useRef(), first = useRef(true);
  const ranked = [...graph.classes].sort((a, b) => b.instances - a.instances || (a.id < b.id ? -1 : 1)), slots = new Map(ranked.slice(0, 8).map((c, i) => [c.id, i])), slotOf = cid => (slots.has(cid) ? slots.get(cid) : null);
  useEffect(() => { eng.current = stage(canvas.current, tip.current, { select: setSel, focus: fid => go("timeline", fid) }); eng.current.setModel(m, slotOf); return () => eng.current.destroy(); }, [m]);
  useEffect(() => { eng.current.setFrame(frame, first.current); first.current = false; }, [frame]);
  useEffect(() => { eng.current.select(sel); }, [sel]);

  // playing: one stop every 0.8 s along the chosen axis
  const live = useRef({}); live.current = { v, k, days, dayStep };
  useEffect(() => { if (!playing) return;
    const id_ = setInterval(() => { const s = live.current;
      if (playing === "tx") { if (s.k >= n) setPlaying(null); else moveK(s.k + 1); }
      else { const nx = s.dayStep(1); if (nx === s.v) setPlaying(null); else moveV(nx); } }, 800);
    return () => clearInterval(id_); }, [playing]);
  const play = ax => { if (playing === ax) return setPlaying(null);
    if (ax === "tx" && k >= n) moveK(0); if (ax === "valid" && !days.some(d => d.day > v)) moveV(days.length ? days[0].day - DAY : m.lo); setPlaying(ax); };

  // the address keeps the point, so a link opens the same moment
  useEffect(() => { const h = setTimeout(() => history.replaceState(null, "", href("timeline", focus ? focus.id : null, { on: v === m.today ? "" : iso(v), known: k >= n ? "" : k === 0 ? "1970-01-01T00:00:00Z" : m.steps[k - 1].at })), 250); return () => clearTimeout(h); }, [v, k]);
  useEffect(() => { const f = e => { if (e.target.closest("input, textarea, select, [role=dialog]")) return;
      if (document.querySelector(".modal")) return;   // a dialog is open: the keys are its own
      if (e.key === "Escape") setSel(focus ? focus.id : null);
      else if (e.key === " " && !e.target.closest("button, a")) { e.preventDefault(); play(axis === "valid" ? "valid" : "tx"); }
      else if (e.key === "ArrowRight" || e.key === "ArrowLeft") { if (e.target.closest("[role=slider]")) return; const d = e.key === "ArrowRight" ? 1 : -1; e.preventDefault(); setPlaying(null);
        if (e.shiftKey) moveV(live.current.dayStep(d)); else moveK(Math.max(0, Math.min(n, live.current.k + d))); } };
    document.addEventListener("keydown", f); return () => document.removeEventListener("keydown", f); }, [axis, playing, days, v, k]);

  const step = k > 0 && k <= n ? m.steps[k - 1] : null;
  const maxDay = Math.max(1, ...days.map(d => d.count)), W = Math.floor(innerWidth / 110);
  const kTicks = useMemo(() => { const out = [{ v: 0, label: "start", anchor: "start" }], every = n <= 12 ? 1 : n <= 40 ? 5 : n <= 100 ? 10 : Math.ceil(n / 80) * 10;
    for (let i = Math.max(every, n <= 12 ? 1 : 0); i < n - every / 2 && i < n; i += every) out.push({ v: i, label: String(i) }); out.push({ v: n, label: "now", anchor: "end" }); return out; }, [n]);
  const dayMarks = useMemo(() => days.map(d => ({ v: d.day, h: 4 + 11 * d.count / maxDay, title: `${fmtDay(d.day)}: ${d.count} began or ended` })), [days]);
  const stepMarks = useMemo(() => m.steps.map((s, i) => { const total = Object.values(s.tally).reduce((a, b) => a + b, 0), fix = (s.tally.redated || 0) + (s.tally.withdrawn || 0) + (s.tally.denied || 0);
    return { v: i + 1, h: Math.min(15, 4 + 2.5 * total), cls: s.kind === "person" ? "person" : fix ? "fix" : "", dot: s.kind === "person", title: `Step ${i + 1}: ${s.label}. ${tallyText(s)}.` }; }), [m]);
  const openHere = () => { timeView.set({ valid_at: v === m.today ? "" : iso(v), tx_at: t == null ? "" : new Date(k === 0 ? dms(m.steps[0].from) - 1000 : dms(t) + 1).toISOString() }); toast(timeView.active() ? "Every screen now shows this point in time. Use the clock in the top bar to come back." : "Every screen shows now."); };
  const visibleEdges = [...frame.edge.values()].filter(e => e.on).length, visibleNodes = [...frame.node.values()].filter(x => x.level === 1).length;
  const facet = [...new Set([...m.nodes.values()].map(x => x.class_id))].map(cid => ({ id: cid, label: (graph.classes.find(c => c.id === cid) || {}).label || cid || "no class" }));

  return html`<div>
    <section class="panel tl-scrub" aria-label="Point in time">
      <div class="tl-axis valid ${axis === "valid" && !pin ? "led" : ""}">
        <div class="tl-name"><b>The world on</b><${Transport} what="change in the world" playing=${playing === "valid"} onPlay=${() => play("valid")} onPrev=${() => { setPlaying(null); moveV(dayStep(-1)); }} onNext=${() => { setPlaying(null); moveV(dayStep(1)); }}/></div>
        <${Track} cls="valid" lo=${m.lo} hi=${m.hi} value=${v} onChange=${x => { setPlaying(null); moveV(x); }} snap=${floorDay} keyStep=${(x, d) => x + d * DAY} flag=${fmtShort} label="Day in the world" valuetext=${fmtDay(v)}
          pin=${pin ? pin.v : null} ticks=${monthTicks(m.lo, m.hi, Math.max(4, W - 5))} marks=${dayMarks}/>
        <div class="tl-value"><div><b>${fmtDay(v)}</b><span class="small dim">${v === m.today ? "today" : v > m.today ? "in the future" : `${plural(Math.round((m.today - v) / DAY), "day")} ago`}</span></div>
          ${v !== m.today && html`<button class="btn sm" onClick=${() => moveV(m.today)}>Today</button>`}</div>
      </div>
      <div class="tl-axis tx ${axis === "tx" && !pin ? "led" : ""}">
        <div class="tl-name"><b>What we knew</b><${Transport} what="step of knowledge" playing=${playing === "tx"} onPlay=${() => play("tx")} onPrev=${() => { setPlaying(null); moveK(Math.max(0, k - 1)); }} onNext=${() => { setPlaying(null); moveK(Math.min(n, k + 1)); }}/></div>
        <${Track} cls="tx" lo=${0} hi=${n} value=${k} onChange=${x => { setPlaying(null); moveK(x); }} snap=${Math.round} keyStep=${(x, d) => x + d} flag=${x => (x >= n ? "now" : x <= 0 ? "start" : "step " + x)} label="Moment of knowledge" valuetext=${stepName(m, k) + (step ? ": " + step.label : "")}
          pin=${pin ? pin.k : null} ticks=${kTicks} marks=${stepMarks}/>
        <div class="tl-value"><div><b>${k >= n ? "Everything known now" : k === 0 ? "Before the first source" : `Step ${k} of ${n}`}</b>
          <span class="small dim" title=${step ? fmtClock(step.at) : ""}>${step ? `${k >= n ? "last: " : ""}${step.label}` : "nothing read yet"}</span></div>
          ${k < n && html`<button class="btn sm" onClick=${() => moveK(n)}>Latest</button>`}</div>
      </div>
      <div class="tl-foot small">
        <span class="tl-legend"><i class="m"></i>a source was read<i class="m fix"></i>it corrected or denied something<i class="m person"></i>a person stepped in</span><span class="grow"></span>
        ${pin ? html`<span class="tl-pinned">Comparing with ${fmtDay(pin.v)}, ${stepName(m, pin.k)}</span><button class="btn sm" onClick=${() => setPin(null)}>Unpin</button>`
          : html`<button class="btn sm quiet" onClick=${() => setPin({ v, k })} title="Keep this point as the one to compare with, then move either slider">Pin this point to compare</button>`}
        <button class="btn sm quiet" onClick=${openHere} title="Put every screen of the workbench at this point in time">Open the workbench at this point</button>
        <span class="faint tl-keys"><kbd>←</kbd><kbd>→</kbd> knowledge · <kbd>Shift</kbd> + arrows world · <kbd>Space</kbd> play</span>
      </div>
    </section>
    ${focus && sel === focus.id && html`<${Story} m=${m} id=${sel} v=${v} t=${t} cmp=${cmp} bad=${bad} onDay=${x => { setPlaying(null); moveV(x); }} onFocus=${fid => go("timeline", fid)} focused=${true}/>`}
    <div class="tl-split">
      <div class="panel tl-stage ${focus ? "focused" : ""}">
        <canvas ref=${canvas} tabindex="0" role="img" aria-label=${`The graph on ${fmtDay(v)}, ${stepName(m, k)}: ${visibleNodes} entities and ${visibleEdges} links. The changes are listed beside it.`}></canvas>
        <div class="gtip" ref=${tip} hidden></div>
        <div class="gzoom"><button class="btn sm" aria-label="Zoom in" onClick=${() => eng.current.zoom(1.3)}>+</button><button class="btn sm" aria-label="Zoom out" onClick=${() => eng.current.zoom(0.77)}>−</button><button class="btn sm" onClick=${() => eng.current.fit()}>Fit</button></div>
        <div class="tl-stamp"><b>${fmtDay(v)}</b><span>${k >= n ? "with everything we know" : k === 0 ? "before the first source" : `as we knew it at step ${k} of ${n}`}</span></div>
        <div class="tl-classes small">${facet.map(c => html`<span><${ShapeIcon} slot=${slotOf(c.id)}/>${c.label}</span>`)}</div>
        <div class="gcount">${plural(visibleNodes, "entity", "entities")} · ${plural(visibleEdges, "link")}${m.film.truncated ? ` · the ${m.nodes.size} most connected of ${m.film.total.entities.toLocaleString()}` : ""}</div>
        <div class="tl-marks small"><span class="tl-badge new">+</span>appeared<span class="tl-badge gone">−</span>went away<span class="tl-badge redated">~</span>dates corrected<span class="tl-badge conflict">!</span>cannot both be true</div>
      </div>
      <${Changes} m=${m} list=${list} bad=${bad} cmp=${cmp} k=${k} v=${v} onPick=${f => setSel(f.s)} onDay=${x => { setPlaying(null); moveV(floorDay(x)); }}/>
    </div>
    ${sel && !(focus && sel === focus.id) && m.nodes.has(sel) && html`<${Story} m=${m} id=${sel} v=${v} t=${t} cmp=${cmp} bad=${bad} onDay=${x => { setPlaying(null); moveV(x); }} onFocus=${fid => go("timeline", fid)} focused=${false} key=${sel}/>`}
    ${m.film.log_cut && html`<p class="small faint" style="margin-top:10px">The record is larger than one timeline can hold, so the oldest versions are left out here.</p>`}
  </div>`;
}

// For the browser test and for anyone scripting the page: the model functions, on the film the page loaded.
window.__timeline = { prepare, at, changes, conflicts, worldDays, edgesAt, txOf, dms };
