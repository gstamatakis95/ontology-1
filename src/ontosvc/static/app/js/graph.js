// Graph: the entities and the facts that link them, drawn as a network you can filter, walk and read back to the source.
// Drawn on a canvas with a small force layout of its own, so a few hundred nodes stay smooth and there is still no build step.
import { html, useState, useEffect, useRef, api, useData, EntityPicker, Status, Quote, href, go, plural, openSource } from "./ui.js";
import { FactBody } from "./facts.js";
import { SavedViews } from "./team.js";

// Eight hues in a fixed order plus a shape, so a class is never told by colour alone. Classes beyond eight are grey circles.
const LIGHT = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const DARK = ["#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef", "#eb6263"];
const SHAPES = ["circle", "square", "diamond", "triangle", "square", "diamond", "triangle", "circle"];
const isDark = () => matchMedia("(prefers-color-scheme: dark)").matches;
const csv = v => (v || "").split(",").filter(Boolean);
const short = (s, n = 24) => s.length > n ? s.slice(0, n - 1) + "…" : s;

function shapePath(c, kind, x, y, r) {
  c.beginPath();
  if (kind === "square") { const s = r * 0.88; c.rect(x - s, y - s, 2 * s, 2 * s); }
  else if (kind === "diamond") { const s = r * 1.2; c.moveTo(x, y - s); c.lineTo(x + s, y); c.lineTo(x, y + s); c.lineTo(x - s, y); c.closePath(); }
  else if (kind === "triangle") { const s = r * 1.25; c.moveTo(x, y - s); c.lineTo(x + s * 0.95, y + s * 0.72); c.lineTo(x - s * 0.95, y + s * 0.72); c.closePath(); }
  else c.arc(x, y, r, 0, 6.2832);
}

const ShapeIcon = ({ slot, size = 12 }) => { const col = slot == null ? "var(--ink-3)" : (isDark() ? DARK : LIGHT)[slot], k = slot == null ? "circle" : SHAPES[slot], h = size / 2;
  return html`<svg width=${size} height=${size} viewBox="0 0 ${size} ${size}" aria-hidden="true" style="flex:none">${
    k === "square" ? html`<rect x="1" y="1" width=${size - 2} height=${size - 2} fill=${col}/>` : k === "diamond" ? html`<path d="M${h} 0L${size} ${h}L${h} ${size}L0 ${h}Z" fill=${col}/>`
    : k === "triangle" ? html`<path d="M${h} 0.5L${size} ${size - 1}L0 ${size - 1}Z" fill=${col}/>` : html`<circle cx=${h} cy=${h} r=${h - 0.5} fill=${col}/>`}</svg>`; };

// The drawing surface. Plain imperative code: it owns positions, the simulation, the view transform and hit testing.
function engine(canvas, tip, on) {
  const c = canvas.getContext("2d");
  let nodes = [], edges = [], byId = new Map(), nbrs = new Map();
  let view = { x: 0, y: 0, k: 1 }, W = 0, H = 0, alpha = 0, raf = 0, moved = false, key = "", sel = null, hover = null, st = {}, slotOf = () => null, dead = false;
  const theme = () => { const cs = getComputedStyle(canvas), v = n => cs.getPropertyValue(n).trim();
    st = { ink: v("--ink"), ink2: v("--ink-2"), ink3: v("--ink-3"), sheet: v("--sheet"), blue: v("--blue"), amber: v("--amber"), pal: isDark() ? DARK : LIGHT, font: v("--ui") || "sans-serif" }; };
  const radius = n => 5 + Math.min(11, 2.2 * Math.sqrt(n.degree));
  const rr = n => n.r / Math.max(0.55, Math.min(1, Math.sqrt(view.k)));
  const world = (px, py) => [(px - view.x) / view.k, (py - view.y) / view.k];

  function setData(d, slots, structureKey) {
    slotOf = slots;
    const next = new Map();
    let fresh = 0;
    const links = new Map();
    for (const e of d.edges) { (links.get(e.source) || links.set(e.source, []).get(e.source)).push(e.target); (links.get(e.target) || links.set(e.target, []).get(e.target)).push(e.source); }
    const spread = 34 * Math.sqrt(d.nodes.length + 1);
    for (const n of d.nodes) {
      const old = byId.get(n.id);
      if (old) { next.set(n.id, Object.assign(old, n)); continue; }
      fresh++;
      const anchor = (links.get(n.id) || []).map(i => byId.get(i)).find(Boolean), a = Math.random() * 6.2832;
      next.set(n.id, { ...n, x: anchor ? anchor.x + Math.cos(a) * 46 : Math.cos(a) * spread * Math.random(), y: anchor ? anchor.y + Math.sin(a) * 46 : Math.sin(a) * spread * Math.random(), vx: 0, vy: 0 });
    }
    const first = !byId.size;
    byId = next; nodes = [...next.values()];
    for (const n of nodes) n.r = radius(n);
    nbrs = new Map(nodes.map(n => [n.id, new Set()]));
    const pair = new Map();
    edges = d.edges.map(e => { const a = e.source < e.target ? e.source : e.target, b = a === e.source ? e.target : e.source, k = a + "|" + b, i = pair.get(k) || 0; pair.set(k, i + 1);
      nbrs.get(e.source).add(e.target); nbrs.get(e.target).add(e.source);
      return { ...e, s: byId.get(e.source), t: byId.get(e.target), i, k, flip: a !== e.source }; });
    for (const e of edges) { const n = pair.get(e.k); e.off = (e.i - (n - 1) / 2) * 22 * (e.flip ? -1 : 1); }
    if (sel && !(sel.type === "node" ? byId.has(sel.id) : edges.some(e => e.id === sel.id))) sel = null;
    const changed = structureKey !== key;
    if (changed) { key = structureKey; moved = false; }
    if (fresh || changed) { alpha = first || changed ? 1 : 0.6; if (first || changed || fresh > 20) for (let i = 0; i < (nodes.length > 400 ? 40 : 140); i++) tick(); if (!moved) fit(); }
    else alpha = Math.max(alpha, 0.02);
    run();
  }

  function tick() {
    const n = nodes.length;
    for (let i = 0; i < n; i++) { const a = nodes[i];
      for (let j = i + 1; j < n; j++) { const b = nodes[j]; let dx = a.x - b.x, dy = a.y - b.y, d2 = dx * dx + dy * dy;
        if (d2 > 250000) continue;
        if (d2 < 1) { dx = Math.random() - 0.5; dy = Math.random() - 0.5; d2 = 1; }
        const f = (1300 + 90 * Math.min(40, a.degree + b.degree)) * alpha / d2; a.vx += dx * f; a.vy += dy * f; b.vx -= dx * f; b.vy -= dy * f; } }
    for (const e of edges) { const dx = e.t.x - e.s.x, dy = e.t.y - e.s.y, d = Math.sqrt(dx * dx + dy * dy) || 1, L = (nodes.length < 45 ? 118 : 80) + e.s.r + e.t.r;
      const f = (d - L) / d * 0.09 * alpha / Math.sqrt(Math.min(e.s.degree, e.t.degree) || 1) * 1.6, fx = dx * f, fy = dy * f;
      e.s.vx += fx; e.s.vy += fy; e.t.vx -= fx; e.t.vy -= fy; }
    for (const a of nodes) { a.vx -= a.x * 0.014 * alpha; a.vy -= a.y * 0.014 * alpha;
      if (a.held) { a.vx = a.vy = 0; continue; }
      a.vx *= 0.62; a.vy *= 0.62; a.x += Math.max(-30, Math.min(30, a.vx)); a.y += Math.max(-30, Math.min(30, a.vy)); }
    alpha *= 0.985;
  }
  function run() { if (raf || dead) return; const step = () => { raf = 0; if (dead) return; if (alpha > 0.012) { tick(); if (!moved) fit(true); draw(); raf = requestAnimationFrame(step); } else draw(); }; raf = requestAnimationFrame(step); }

  function fit(quiet) {
    if (!nodes.length || !W) return;
    let x0 = 1e9, y0 = 1e9, x1 = -1e9, y1 = -1e9;
    for (const n of nodes) { x0 = Math.min(x0, n.x - n.r); y0 = Math.min(y0, n.y - n.r); x1 = Math.max(x1, n.x + n.r); y1 = Math.max(y1, n.y + n.r + 14); }
    const k = Math.min(1.5, (W - 90) / Math.max(1, x1 - x0), (H - 80) / Math.max(1, y1 - y0));
    view = { k, x: W / 2 - (x0 + x1) / 2 * k, y: H / 2 - (y0 + y1) / 2 * k };
    if (!quiet) { moved = false; draw(); }
  }
  function zoom(f, px = W / 2, py = H / 2) { const k = Math.max(0.08, Math.min(5, view.k * f)), r = k / view.k; view = { k, x: px - (px - view.x) * r, y: py - (py - view.y) * r }; moved = true; draw(); }

  const ctrl = e => { const mx = (e.s.x + e.t.x) / 2, my = (e.s.y + e.t.y) / 2, dx = e.t.x - e.s.x, dy = e.t.y - e.s.y, d = Math.sqrt(dx * dx + dy * dy) || 1; return [mx - dy / d * e.off * 2, my + dx / d * e.off * 2]; };
  const onCurve = (e, t, q) => { const u = 1 - t; return [u * u * e.s.x + 2 * u * t * q[0] + t * t * e.t.x, u * u * e.s.y + 2 * u * t * q[1] + t * t * e.t.y]; };

  function draw() {
    if (!W) return;
    const d = devicePixelRatio || 1, k = view.k;
    c.setTransform(d, 0, 0, d, 0, 0); c.clearRect(0, 0, W, H);
    c.translate(view.x, view.y); c.scale(k, k);
    const active = hover && hover.type === "node" ? hover.id : sel && sel.type === "node" ? sel.id : null;
    const lit = active ? nbrs.get(active) : null;
    const hot = e => (sel && sel.type === "edge" && sel.id === e.id) || (hover && hover.type === "edge" && hover.id === e.id);
    const labelAll = edges.length <= 36 || (k > 1.25 && edges.length < 500);
    const labels = [];
    for (const e of edges) {
      const near = active && (e.source === active || e.target === active), h = hot(e);
      c.globalAlpha = active && !near ? 0.12 : h || near ? 0.95 : 0.5;
      c.strokeStyle = h ? st.blue : e.flagged ? st.amber : st.ink3;
      c.lineWidth = (1 + Math.min(3, Math.log2(e.count)) + (h ? 1 : 0)) / Math.max(0.7, Math.sqrt(k));
      c.setLineDash(e.stance === "asserted" ? [] : [5 / k, 4 / k]);
      const q = ctrl(e); c.beginPath(); c.moveTo(e.s.x, e.s.y); c.quadraticCurveTo(q[0], q[1], e.t.x, e.t.y); c.stroke(); c.setLineDash([]);
      const len = Math.hypot(e.t.x - e.s.x, e.t.y - e.s.y) || 1, t = Math.max(0.5, 1 - (rr(e.t) * 1.25 + 3) / len), p = onCurve(e, t, q), p0 = onCurve(e, t - 0.04, q), a = Math.atan2(p[1] - p0[1], p[0] - p0[0]), s = 5.5 / Math.max(0.7, Math.sqrt(k));
      c.fillStyle = c.strokeStyle; c.beginPath(); c.moveTo(p[0], p[1]); c.lineTo(p[0] - s * Math.cos(a - 0.45), p[1] - s * Math.sin(a - 0.45)); c.lineTo(p[0] - s * Math.cos(a + 0.45), p[1] - s * Math.sin(a + 0.45)); c.closePath(); c.fill();
      if (h || near || (labelAll && !active)) labels.push([e, onCurve(e, 0.58, q), h]);
    }
    c.globalAlpha = 1;
    const fs = 11 / k; c.font = `${fs}px ${st.font}`; c.textAlign = "center"; c.textBaseline = "middle";
    for (const [e, p, h] of labels) { const text = e.label + (e.count > 1 ? ` ×${e.count}` : ""), w = c.measureText(text).width + 6 / k;
      c.fillStyle = st.sheet; c.globalAlpha = 0.88; c.fillRect(p[0] - w / 2, p[1] - fs * 0.7, w, fs * 1.4); c.globalAlpha = 1; c.fillStyle = h ? st.blue : st.ink2; c.fillText(text, p[0], p[1]); }
    for (const n of nodes) {
      const slot = slotOf(n.class_id), dim = active && n.id !== active && !lit.has(n.id);
      c.globalAlpha = dim ? 0.18 : 1;
      const R = rr(n);
      shapePath(c, slot == null ? "circle" : SHAPES[slot], n.x, n.y, R);
      c.fillStyle = slot == null ? st.ink3 : st.pal[slot]; c.fill(); c.lineWidth = 2 / Math.max(1, k); c.strokeStyle = st.sheet; c.stroke();
      const picked = sel && sel.type === "node" && sel.id === n.id;
      if (n.focus || picked) { c.beginPath(); c.arc(n.x, n.y, R * 1.3 + 3 / k, 0, 6.2832); c.lineWidth = (picked ? 2.5 : 1.5) / Math.max(0.7, Math.sqrt(k)); c.strokeStyle = picked ? st.blue : st.ink; c.stroke(); }
    }
    // Names: the most important first, and only where they do not collide.
    const order = [...nodes].sort((a, b) => ((b.id === active) - (a.id === active)) || ((lit ? lit.has(b.id) : 0) - (lit ? lit.has(a.id) : 0)) || (b.focus - a.focus) || (b.degree - a.degree));
    const cap = k < 0.3 ? 14 : k < 0.5 ? 40 : k < 0.8 ? 90 : 1e9, boxes = [];
    const lf = 12 / k; c.textBaseline = "top";
    let drawn = 0;
    for (const n of order) {
      const must = n.id === active || (sel && sel.type === "node" && sel.id === n.id);
      if (!must && (drawn >= cap || (active && !lit.has(n.id)))) continue;
      const text = short(n.name) + (n.more ? `  +${n.more}` : "");
      c.font = `${n.focus || must ? 600 : 400} ${lf}px ${st.font}`;
      const w = c.measureText(text).width, x = n.x - w / 2, y = n.y + rr(n) * 1.25 + 3 / k, box = [x - 2 / k, y, x + w + 2 / k, y + lf * 1.15];
      if (!must && boxes.some(b => box[0] < b[2] && box[2] > b[0] && box[1] < b[3] && box[3] > b[1])) continue;
      boxes.push(box); drawn++;
      c.globalAlpha = 1; c.lineWidth = 3 / k; c.strokeStyle = st.sheet; c.lineJoin = "round"; c.strokeText(text, n.x, y); c.fillStyle = st.ink; c.fillText(text, n.x, y);
    }
    c.globalAlpha = 1;
  }

  function hit(px, py) {
    const [x, y] = world(px, py), pad = 4 / view.k;
    for (let i = nodes.length - 1; i >= 0; i--) { const n = nodes[i]; if ((n.x - x) ** 2 + (n.y - y) ** 2 <= (rr(n) * 1.2 + pad) ** 2) return { type: "node", id: n.id, n }; }
    let best = null, bd = (6 / view.k) ** 2;
    for (const e of edges) { const q = ctrl(e); for (let t = 0.1; t <= 0.9; t += 0.1) { const p = onCurve(e, t, q), d = (p[0] - x) ** 2 + (p[1] - y) ** 2; if (d < bd) { bd = d; best = { type: "edge", id: e.id, e }; } } }
    return best;
  }
  function showTip(h, px, py) {
    if (!h) { tip.hidden = true; return; }
    tip.textContent = "";
    const b = document.createElement("b"), s = document.createElement("span");
    if (h.type === "node") { b.textContent = h.n.name; s.textContent = `${h.n.class || "no class"} · ${plural(h.n.degree, "linked entity", "linked entities")}${h.n.more ? `, ${h.n.more} not shown` : ""}`; }
    else { b.textContent = `${h.e.s.name} · ${h.e.label} · ${h.e.t.name}`; s.textContent = `${plural(h.e.count, "fact")} · confidence ${h.e.confidence.toFixed(2)}${h.e.flagged ? " · needs a look" : ""}`; }
    tip.append(b, s); tip.hidden = false;
    tip.style.left = Math.min(W - tip.offsetWidth - 6, px + 14) + "px"; tip.style.top = Math.max(4, py - tip.offsetHeight - 10) + "px";
  }

  let drag = null;
  const at = e => { const r = canvas.getBoundingClientRect(); return [e.clientX - r.left, e.clientY - r.top]; };
  const down = e => { const [px, py] = at(e), h = hit(px, py); canvas.setPointerCapture(e.pointerId);
    drag = { px, py, far: false, node: h && h.type === "node" ? h.n : null, h }; if (drag.node) drag.node.held = true; };
  const move = e => { const [px, py] = at(e);
    if (drag) { const dx = px - drag.px, dy = py - drag.py; if (!drag.far && dx * dx + dy * dy < 16) return; drag.far = true; tip.hidden = true;
      if (drag.node) { const [x, y] = world(px, py); drag.node.x = x; drag.node.y = y; alpha = Math.max(alpha, 0.25); run(); }
      else { view.x += dx; view.y += dy; drag.px = px; drag.py = py; moved = true; draw(); }
      return; }
    const h = hit(px, py), was = hover; hover = h ? { type: h.type, id: h.id } : null; canvas.style.cursor = h ? "pointer" : "grab";
    if ((was && was.id) !== (hover && hover.id)) draw();
    showTip(h, px, py); };
  const up = () => { if (!drag) return; const d = drag; drag = null; if (d.node) d.node.held = false;
    if (!d.far) { sel = d.h ? { type: d.h.type, id: d.h.id } : null; on.select(sel); draw(); } };
  const dbl = e => { const h = hit(...at(e)); if (h && h.type === "node") on.expand(h.id); };
  const wheel = e => { e.preventDefault(); zoom(Math.exp(-e.deltaY * 0.0016), ...at(e)); };
  const leave = () => { if (hover) { hover = null; draw(); } tip.hidden = true; };
  const keys = e => { const s = 60; if (e.key === "+" || e.key === "=") zoom(1.25); else if (e.key === "-") zoom(0.8); else if (e.key === "0") fit();
    else if (e.key === "ArrowLeft") view.x += s; else if (e.key === "ArrowRight") view.x -= s; else if (e.key === "ArrowUp") view.y += s; else if (e.key === "ArrowDown") view.y -= s; else return;
    e.preventDefault(); moved = true; draw(); };
  canvas.addEventListener("pointerdown", down); canvas.addEventListener("pointermove", move); canvas.addEventListener("pointerup", up); canvas.addEventListener("pointercancel", up);
  canvas.addEventListener("dblclick", dbl); canvas.addEventListener("wheel", wheel, { passive: false }); canvas.addEventListener("pointerleave", leave); canvas.addEventListener("keydown", keys);
  const resize = () => { const r = canvas.getBoundingClientRect(), d = devicePixelRatio || 1; if (!r.width) return; const was = W; W = r.width; H = r.height; canvas.width = Math.round(W * d); canvas.height = Math.round(H * d); if (!was && nodes.length && !moved) fit(true); draw(); };
  const ro = new ResizeObserver(resize); ro.observe(canvas);
  const mq = matchMedia("(prefers-color-scheme: dark)"), retheme = () => { theme(); draw(); }; mq.addEventListener("change", retheme);
  theme(); resize();
  // For the browser test and for anyone scripting the page: where a node or an edge is on screen.
  canvas.__graph = { ids: () => nodes.map(n => n.id), settled: () => alpha <= 0.012, zoom: () => view.k,
    at: id => { const n = byId.get(id), r = canvas.getBoundingClientRect(); return n ? [r.left + view.x + n.x * view.k, r.top + view.y + n.y * view.k] : null; },
    edgeAt: id => { const e = edges.find(x => x.id === id), r = canvas.getBoundingClientRect(); if (!e) return null; const p = onCurve(e, 0.5, ctrl(e)); return [r.left + view.x + p[0] * view.k, r.top + view.y + p[1] * view.k]; } };
  return { setData, fit: () => fit(), zoom, select: s => { sel = s; draw(); }, redraw: () => { theme(); draw(); },
    destroy: () => { dead = true; cancelAnimationFrame(raf); ro.disconnect(); mq.removeEventListener("change", retheme); } };
}

function NodePanel({ id, node, q, set, pick }) {
  const state = useData(() => api(`/ui/entities/${id}`), [id]);
  const focus = csv(q.focus);
  const e = state.data;
  const live = e ? e.facts.filter(f => f.state === "committed" || f.state === "pending") : [];
  const attrs = live.filter(f => !f.object), links = live.filter(f => f.object && f.subject);
  const groups = new Map();
  for (const f of links) { const out = f.subject.id === id, k = f.property.id + (out ? ">" : "<"); const g = groups.get(k) || groups.set(k, { label: f.property.label, out, items: [] }).get(k), o = out ? f.object : f.subject; if (!g.items.some(x => x.id === o.id)) g.items.push(o); }
  return html`<div class="gpanel">
    <div class="gp-head"><div><h2><a href=${href("entities", id)} title="Open this entity's page">${node.name}</a></h2>
      <div class="row" style="gap:8px;margin-top:3px"><span class="tag class">${node.class || "no class"}</span><${Status} status=${node.review}/></div></div></div>
    <div class="row" style="gap:6px;flex-wrap:wrap;margin:10px 0">
      ${!(focus.length === 1 && focus[0] === id) && html`<button class="btn sm" onClick=${() => set({ focus: id, hide: "" })} title="Show only this entity and what it links to">Focus here</button>`}
      ${!focus.includes(id) && html`<button class="btn sm" onClick=${() => set({ focus: [...focus, id].join(",") })}>${node.more ? `Show ${plural(node.more, "more neighbour")}` : "Add to focus"}</button>`}
      ${!node.focus && html`<button class="btn sm quiet" onClick=${() => { pick(null); set({ hide: [...csv(q.hide), id].join(",") }); }}>Hide</button>`}
      <a class="btn sm quiet" href=${href("entities", id)}>Open page</a></div>
    ${!e ? html`<div class="help">Loading</div>` : html`
      ${attrs.length > 0 && html`<h3>What is known</h3><dl class="gattr">${attrs.slice(0, 10).map(f => html`<dt>${f.property.label}</dt><dd>${String(f.value ?? "")}
        ${f.evidence && f.evidence[0] && html`<button class="plain src" title="Read this in its source" onClick=${() => openSource(f.evidence[0].doc_id, [f.evidence[0].start, f.evidence[0].end], f.id)}>source</button>`}</dd>`)}</dl>
        ${attrs.length > 10 && html`<a class="help" href=${href("entities", id)}>and ${attrs.length - 10} more on its page</a>`}`}
      <h3>Linked to</h3>
      ${groups.size ? [...groups.values()].map(g => html`<div class="glinks"><span class="help">${g.out ? g.label : `${g.label} (incoming)`}</span>
        ${g.items.slice(0, 12).map(o => html`<button class="plain" onClick=${() => pick({ type: "node", id: o.id })} title="Select in the graph">${o.name}</button>`)}
        ${g.items.length > 12 && html`<span class="help">and ${g.items.length - 12} more</span>`}</div>`) : html`<p class="help">No links to other entities.</p>`}
      ${e.documents.length > 0 && html`<h3>Mentioned in</h3><div class="glinks">${e.documents.slice(0, 6).map(d => html`<a href=${href("sources", d.id)}>${d.title || "Untitled source"}<span class="help"> · ${plural(d.mentions, "mention")}</span></a>`)}</div>`}`}
  </div>`;
}

function EdgePanel({ edge, name, graph, pick }) {
  const state = useData(() => api("/ui/instances/facts", { params: { ids: edge.facts.join(",") } }), [edge.facts.join(",")]);
  return html`<div class="gpanel">
    <div class="gp-head"><h2 style="font-size:16px"><button class="plain" onClick=${() => pick({ type: "node", id: edge.source })}>${name(edge.source)}</button>
      <span class="faint" style="font-weight:400"> ${edge.label} </span><button class="plain" onClick=${() => pick({ type: "node", id: edge.target })}>${name(edge.target)}</button>
      ${edge.stance !== "asserted" && html` <span class="tag ${edge.stance}" style="font-weight:400;vertical-align:middle">${edge.stance}</span>`}</h2></div>
    <p class="help" style="margin:6px 0 10px">${plural(edge.count, "fact")} behind this link. Each quote opens the source at the words it came from.</p>
    ${!state.data ? html`<div class="help">Loading</div>` : state.data.map(f => html`<div class="gfact" key=${f.id}><${FactBody} f=${f} properties=${graph.properties} quotes=${2} showTriple=${false}/></div>`)}
    ${edge.count > edge.facts.length && html`<a class="help" href=${href("facts", null, { entity_id: edge.source, property_id: edge.property_id })}>See all ${edge.count} in the facts list</a>`}
  </div>`;
}

export function GraphView({ query, graph }) {
  const q = { focus: "", depth: "1", class_id: "", property_id: "", review: "", conf: "", flagged: "", hide: "", limit: "150", ...query };
  const set = patch => go("graph", null, { ...q, ...patch });
  const params = { focus: q.focus, depth: q.depth, class_id: q.class_id, property_id: q.property_id, review: q.review, min_conf: q.conf || null, flagged: q.flagged || null, hide: q.hide, limit: q.limit };
  const state = useData(() => api("/ui/instances/graph", { params }), [JSON.stringify(params)]);
  const [sel, setSel] = useState(null);
  const canvas = useRef(), tip = useRef(), eng = useRef(), latest = useRef({});
  // A class keeps its colour and shape whatever the filters are: slots go to the classes with the most entities overall.
  const ranked = [...graph.classes].sort((a, b) => b.instances - a.instances || (a.id < b.id ? -1 : 1));
  const slots = new Map(ranked.slice(0, 8).map((c, i) => [c.id, i]));
  const slotOf = id => slots.has(id) ? slots.get(id) : null;
  latest.current = { q, set };
  useEffect(() => { eng.current = engine(canvas.current, tip.current, { select: setSel, expand: id => { const { q, set } = latest.current, f = csv(q.focus); if (!f.includes(id)) set({ focus: [...f, id].join(",") }); } });
    return () => eng.current.destroy(); }, []);
  const d = state.data;
  const stage = useRef();
  useEffect(() => { const size = () => { const el = stage.current; if (!el || innerWidth <= 980) { if (el) el.style.height = ""; return; } const h = Math.max(440, innerHeight - el.getBoundingClientRect().top - scrollY - 26) + "px"; el.style.height = h; el.nextElementSibling.style.maxHeight = h; };
    size(); addEventListener("resize", size); return () => removeEventListener("resize", size); });
  useEffect(() => { if (d) eng.current.setData(d, slotOf, [q.focus, q.depth, q.class_id, q.property_id, q.review, q.conf, q.flagged, q.limit].join("/")); }, [d]);
  const pick = s => { setSel(s); eng.current.select(s); };
  const node = sel && sel.type === "node" && d ? d.nodes.find(n => n.id === sel.id) : null;
  const edge = sel && sel.type === "edge" && d ? d.edges.find(e => e.id === sel.id) : null;
  const name = id => { const n = d && d.nodes.find(x => x.id === id); return n ? n.name : id; };
  const classes = csv(q.class_id), toggleClass = id => set({ class_id: (classes.includes(id) ? classes.filter(c => c !== id) : [...classes, id]).join(",") });
  const facet = d ? d.facets.class : [];
  const filtered = q.class_id || q.property_id || q.review || q.conf || q.flagged || q.hide;
  return html`<div class="graphpage">
    <div class="page-head"><div><h1>Graph</h1><p class="lede">The entities the agents found and the facts that link them. Click a node or a link to read what is behind it; double-click a node to bring in its neighbours.</p></div>
      <span class="grow"></span><${SavedViews} view="graph" query=${q}/></div>
    <div class="toolbar">
      <span style="width:220px"><${EntityPicker} value=${null} placeholder="Find an entity to focus on" onPick=${e => e && set({ focus: e.id, hide: "" })}/></span>
      <select class="field" value=${q.property_id} onChange=${e => set({ property_id: e.target.value })} aria-label="Relation"><option value="">Any relation</option>
        ${(d ? d.facets.property : []).map(p => html`<option value=${p.id}>${p.label} (${p.n})</option>`)}</select>
      <select class="field" value=${q.review} onChange=${e => set({ review: e.target.value })} aria-label="Review status"><option value="">Any status</option><option value="UNREVIEWED">Unreviewed facts</option><option value="REVIEWED,ACCEPTED">Checked by a person</option><option value="ACCEPTED">Accepted facts</option></select>
      <select class="field" value=${q.conf} onChange=${e => set({ conf: e.target.value })} aria-label="Confidence"><option value="">Any confidence</option><option value="0.6">Confidence 0.6 or more</option><option value="0.8">Confidence 0.8 or more</option><option value="0.9">Confidence 0.9 or more</option></select>
      <label class="row" style="gap:5px"><input type="checkbox" checked=${q.flagged === "true"} onChange=${e => set({ flagged: e.target.checked ? "true" : "" })}/>Needs a look</label>
      <span class="grow"></span>
      <select class="field" value=${q.limit} onChange=${e => set({ limit: e.target.value })} aria-label="How many entities to draw">${["50", "150", "300", "600"].map(n => html`<option value=${n}>Up to ${n} entities</option>`)}</select>
    </div>
    ${(d && d.focus.length > 0) && html`<div class="toolbar"><span class="help">Neighbourhood of</span>
      ${d.focus.map(f => html`<span class="chip">${f.name}<button aria-label="Remove ${f.name} from the focus" onClick=${() => set({ focus: csv(q.focus).filter(x => x !== f.id).join(",") })}>×</button></span>`)}
      <div class="seg" role="group" aria-label="How far to walk"><button aria-pressed=${q.depth !== "2"} onClick=${() => set({ depth: "1" })}>1 step</button><button aria-pressed=${q.depth === "2"} onClick=${() => set({ depth: "2" })}>2 steps</button></div>
      <button class="btn sm quiet" onClick=${() => set({ focus: "", depth: "1", hide: "" })}>Back to the whole graph</button></div>`}
    <div class="legend" role="group" aria-label="Classes. Click one to show only that class.">
      ${facet.map(c => html`<button class="lg" aria-pressed=${classes.includes(c.id)} onClick=${() => toggleClass(c.id)} title=${`${c.n} linked ${c.n === 1 ? "entity" : "entities"}, ${c.shown} drawn`}>
        <${ShapeIcon} slot=${slotOf(c.id)}/>${c.label}<span class="n">${c.n}</span></button>`)}
      ${filtered && html`<button class="btn sm quiet" onClick=${() => set({ class_id: "", property_id: "", review: "", conf: "", flagged: "", hide: "" })}>Clear filters</button>`}
    </div>
    <div class="gsplit">
      <div class="gstage panel" ref=${stage}>
        <canvas ref=${canvas} tabindex="0" role="img" aria-label=${d ? `Graph of ${d.nodes.length} entities and ${d.edges.length} links. The same content is listed beside it.` : "Graph"}></canvas>
        <div class="gtip" ref=${tip} hidden></div>
        <div class="gzoom"><button class="btn sm" aria-label="Zoom in" onClick=${() => eng.current.zoom(1.3)}>+</button><button class="btn sm" aria-label="Zoom out" onClick=${() => eng.current.zoom(0.77)}>−</button><button class="btn sm" onClick=${() => eng.current.fit()}>Fit</button></div>
        ${d && html`<div class="gcount">${(d.focus.length ? d.truncated : d.nodes.length < d.total.nodes)
          ? `Showing ${d.nodes.length} of ${(d.focus.length ? d.reachable : d.total.nodes).toLocaleString()} entities${d.focus.length ? " in this neighbourhood" : ", the most connected first"}`
          : plural(d.nodes.length, "entity", "entities")} · ${plural(d.edges.length, "link")}</div>`}
        ${d && !d.nodes.length && html`<div class="empty gempty"><b>Nothing to draw with these filters</b>Clear a filter, or run the agents from the overview so there are facts that link entities.</div>`}
        ${state.error && !d && html`<div class="empty gempty err"><b>Could not load the graph</b>${state.error.message}</div>`}
      </div>
      <aside class="panel gside" aria-label="Details">
        ${node ? html`<${NodePanel} key=${node.id} id=${node.id} node=${node} q=${q} set=${set} pick=${pick}/>`
          : edge ? html`<${EdgePanel} key=${edge.id} edge=${edge} name=${name} graph=${graph} pick=${pick}/>`
          : html`<div class="gpanel"><h3 style="margin-top:0">Most connected</h3>
            ${d ? html`<ol class="gtop">${[...d.nodes].sort((a, b) => b.degree - a.degree).slice(0, 14).map(n => html`<li><button class="plain" onClick=${() => pick({ type: "node", id: n.id })}><${ShapeIcon} slot=${slotOf(n.class_id)} size=${10}/>${n.name}</button><span class="help">${n.degree}</span></li>`)}</ol>` : html`<div class="help">Loading</div>`}
            <h3>Reading the graph</h3>
            <ul class="gkey"><li><b>Size</b> of a node is how many entities it links to.</li><li><b>Thickness</b> of a link is how many facts say it.</li>
              <li><span class="sw amber"></span>A link the agents were unsure about.</li><li><span class="sw dash"></span>Said as a possibility, a request or a denial.</li>
              <li><b>+3</b> after a name: three neighbours are not drawn yet.</li><li>Drag to move, scroll to zoom, <kbd>0</kbd> to fit.</li></ul></div>`}
      </aside>
    </div>
  </div>`;
}
