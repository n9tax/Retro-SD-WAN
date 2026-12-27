"use strict";
// ---------- network map ----------
// Discovery is explicit (Discover button) and stored server-side together
// with the node positions, so opening the tab just draws the stored map.
//
// Layout: linked devices pull together on springs, everything else pushes
// apart, and a final pass moves things until no link is flatter than
// NM_MIN_ANGLE (which leaves room to stack a link's subnet labels beside
// it) and no link runs underneath a device it doesn't touch.
let NM = null;                 // stored map {graph, positions, discovered_at, took_sec}
let NM_POS = {};               // node key -> {x, y} in world coordinates
let NM_VIEW = { x: 30, y: 30, k: 1 };
let NM_SEL = null;             // {type: "node"|"edge", id}
let NM_VM = null;              // derived view model, see nmModel()
let NM_SAVE_T = null;
let NM_FITTED = false;
const NM_OPT = { links: true, l3: true, segments: true, clouds: true, phones: true, unmanaged: true,
                 subnets: true, ifnames: true };

const NM_STYLE = {
  router: { rx: 10, h: 46, h1: 34, minw: 130 },
  switch: { rx: 3, h: 46, h1: 34, minw: 130 },
  phone:  { rx: 6, h: 40, h1: 30, minw: 110 },
  host:   { rx: 6, h: 44, h1: 32, minw: 120 },
  cloud:  { rx: 22, h: 44, h1: 40, minw: 150, dash: "6,4" },
  lan:    { rx: 15, h: 30, h1: 30, minw: 110 },
};
const NM_GAPX = 70, NM_GAPY = 110, NM_STAGGER = 60;
const NM_MIN_DY = 34, NM_MIN_ANGLE = 6;      // no link flatter than 6° — never looks horizontal
const NM_MAX_LABELS = 12;
const NM_PIPE_NETS = 4;        // a single link carrying this many networks is drawn as a pipe

// ----- view model -----
function nmModel() {
  const nodes = new Map();
  for (const n of NM.graph.nodes) {
    const kind = n.kind in NM_STYLE ? n.kind : "host";
    const host = String(n.hostname || n.label || n.key);
    const title = String(n.label || n.key);
    const sub = kind === "lan" ? "" : (n.detail || [])[0] || n.platform || "";
    const st = NM_STYLE[kind];
    const w = Math.round(Math.min(300, Math.max(st.minw, title.length * 7.8 + 26, Math.min(44, sub.length) * 6.1 + 22)));
    nodes.set(n.key, { key: n.key, n, kind, title, sub, host, w, h: sub ? st.h : st.h1 });
  }
  // Shared segments with exactly the same members are one path (the VLANs /
  // tunnels of one set of routers): fold them into one bubble that lists
  // every network. The first key (sorted) keeps its saved position.
  const lanMembers = new Map();
  for (const e of NM.graph.edges) {
    if (e.kind !== "member") continue;
    const [lan, dev] = nodes.get(e.a)?.kind === "lan" ? [e.a, e.b] : [e.b, e.a];
    if (nodes.get(lan)?.kind !== "lan") continue;
    if (!lanMembers.has(lan)) lanMembers.set(lan, new Set());
    lanMembers.get(lan).add(dev);
  }
  const bySet = new Map(), lanInto = new Map();
  for (const [lan, members] of lanMembers) {
    const sig = [...members].sort().join("\u0000");
    if (!bySet.has(sig)) bySet.set(sig, []);
    bySet.get(sig).push(lan);
  }
  for (const lans of bySet.values()) {
    lans.sort();
    const rep = nodes.get(lans[0]);
    rep.nets = lans.map((k) => String(nodes.get(k).n.label || k));
    if (lans.length < 2) continue;
    for (const k of lans.slice(1)) { lanInto.set(k, lans[0]); nodes.delete(k); }
    rep.title = `${rep.nets[0]} +${lans.length - 1}`;
    rep.w = Math.round(Math.max(NM_STYLE.lan.minw, rep.title.length * 7.8 + 26));
  }
  // Several links between the same two devices (a port-channel, parallel
  // radios, a device's tunnels into one segment), or one link carrying
  // many networks (a VLAN trunk): one pipe instead of a fan of lines.
  const byPair = new Map();
  for (const e0 of NM.graph.edges) {
    const e = { ...e0, a: lanInto.get(e0.a) || e0.a, b: lanInto.get(e0.b) || e0.b };
    if (!nodes.has(e.a) || !nodes.has(e.b) || e.a === e.b) continue;
    const k = [e.a, e.b].sort().join("\u0000");
    if (!byPair.has(k)) byPair.set(k, []);
    byPair.get(k).push(e);
  }
  const edges = [];
  for (const list of byPair.values()) {
    const nets = [...new Set(list.flatMap((e) => e.labels || []))];
    if (list.length === 1 && nets.length < NM_PIPE_NETS) {
      const e = list[0];
      edges.push({ ...e, id: `${e.a}|${e.a_if}|${e.b}|${e.b_if}` });
      continue;
    }
    const { a, b } = list[0];
    const ports = (key) => [...new Set(list.map((e) => (e.a === key ? e.a_if : e.b_if)).filter(Boolean))];
    const short = (ps) => ps.length <= 2 ? ps.join(", ") : `${ps[0]} +${ps.length - 1}`;
    edges.push({
      a, b, pipe: true, parts: list, labels: nets,
      kind: list.some((e) => e.kind === "link") ? "link" : list[0].kind,
      via: [...new Set(list.flatMap((e) => e.via || []))],
      a_if: short(ports(a)), b_if: short(ports(b)),
      id: `pipe|${[a, b].sort().join("|")}`,
    });
  }
  const adj = new Map([...nodes.keys()].map((k) => [k, new Set()]));
  for (const e of edges) { adj.get(e.a).add(e.b); adj.get(e.b).add(e.a); }
  return { nodes, edges, adj };
}

// ----- automatic layout -----
// Devices as boxes on springs: every pair pushes apart, linked pairs pull
// together (harder the more links), a weak pull to the middle keeps stray
// pieces close. Deterministic — it starts from the breadth-first rows. Then
// boxes that still overlap are pushed apart.
function nmForceUnits(units, pairs) {
  const n = units.length;
  if (n < 3) return;
  const idx = new Map(units.map((u, i) => [u, i]));
  const P = units.map((u) => ({ x: u.x + u.w / 2, y: (u.y || 0) + u.h / 2 }));
  const R = units.map((u) => Math.hypot(u.w, u.h) / 2);
  const w = new Map();                              // "i|j" -> number of links
  for (const [a, b] of pairs) {
    if (a === b) continue;
    const [i, j] = [idx.get(a), idx.get(b)].sort((x, y) => x - y);
    w.set(i + "|" + j, (w.get(i + "|" + j) || 0) + 1);
  }
  const links = [...w].map(([k, c]) => [...k.split("|").map(Number), Math.min(4, c)]);
  const GAP = 90;
  const iters = 350;
  for (let it = 0; it < iters; it++) {
    const t = 120 * (1 - it / iters) + 2;           // cooling: max move this round
    const F = P.map(() => ({ x: 0, y: 0 }));
    let cx = 0, cy = 0;
    for (const p of P) { cx += p.x / n; cy += p.y / n; }
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        const dx = P[j].x - P[i].x, dy = P[j].y - P[i].y;
        const d = Math.max(1, Math.hypot(dx, dy));
        const k = R[i] + R[j] + GAP;
        if (d >= k * 1.3) continue;                 // short-range push only: stays compact
        const f = (k * 1.3 - d) * 0.25;
        F[i].x -= dx / d * f; F[i].y -= dy / d * f;
        F[j].x += dx / d * f; F[j].y += dy / d * f;
      }
    }
    for (const [i, j, c] of links) {
      const dx = P[j].x - P[i].x, dy = P[j].y - P[i].y;
      const d = Math.max(1, Math.hypot(dx, dy));
      const k = R[i] + R[j] + GAP;
      const f = (d - k) * 0.12 * (1 + 0.5 * (c - 1));    // pull toward the ideal distance
      F[i].x += dx / d * f; F[i].y += dy / d * f;
      F[j].x -= dx / d * f; F[j].y -= dy / d * f;
    }
    for (let i = 0; i < n; i++) {
      // pulled to the middle, harder vertically: screens are wide, not tall
      F[i].x += (cx - P[i].x) * 0.02; F[i].y += (cy - P[i].y) * 0.05;
      const m = Math.hypot(F[i].x, F[i].y);
      if (m > t) { F[i].x *= t / m; F[i].y *= t / m; }
      P[i].x += F[i].x; P[i].y += F[i].y;
    }
  }
  // no two boxes may overlap (with a margin): push each pair apart along
  // the axis where they overlap least
  for (let pass = 0; pass < 300; pass++) {
    let moved = false;
    for (let i = 0; i < n; i++) {
      for (let j = i + 1; j < n; j++) {
        const ox = (units[i].w + units[j].w) / 2 + 40 - Math.abs(P[j].x - P[i].x);
        const oy = (units[i].h + units[j].h) / 2 + 40 - Math.abs(P[j].y - P[i].y);
        if (ox <= 0 || oy <= 0) continue;
        moved = true;
        if (ox < oy) {
          const s = (P[j].x >= P[i].x ? 1 : -1) * ox / 2;
          P[i].x -= s; P[j].x += s;
        } else {
          const s = (P[j].y >= P[i].y ? 1 : -1) * oy / 2;
          P[i].y -= s; P[j].y += s;
        }
      }
    }
    if (!moved) break;
  }
  units.forEach((u, i) => { u.x = P[i].x - u.w / 2; u.y = P[i].y - u.h / 2; });
}

function nmAutoLayout(vm) {
  const units = [], unitOf = new Map();
  for (const v of vm.nodes.values()) {
    const u = { id: v.key, v, w: v.w, h: v.h, cloud: v.kind === "cloud" };
    units.push(u);
    unitOf.set(v.key, u);
  }
  const uadj = new Map(units.map((u) => [u, new Set()]));
  for (const e of vm.edges) {
    const a = unitOf.get(e.a), b = unitOf.get(e.b);
    if (a !== b) { uadj.get(a).add(b); uadj.get(b).add(a); }
  }
  const managed = (u) => (u.v.n.managed ? 1 : 0);
  const touchesCloud = (u) => [...uadj.get(u)].some((x) => x.cloud);

  // rows = BFS depth from the device nearest the way out (a cloud), else the
  // best connected; every disconnected piece gets its own root on row 0
  const depth = new Map();
  const roots = units.filter((u) => !u.cloud).sort((a, b) =>
    touchesCloud(b) - touchesCloud(a) || managed(b) - managed(a) ||
    uadj.get(b).size - uadj.get(a).size || a.id.localeCompare(b.id));
  for (const root of roots) {
    if (depth.has(root)) continue;
    depth.set(root, 0);
    const q = [root];
    while (q.length) {
      const u = q.shift();
      for (const w of uadj.get(u)) {
        if (depth.has(w)) continue;
        depth.set(w, w.cloud && depth.get(u) === 0 ? -1 : depth.get(u) + 1);
        if (!w.cloud) q.push(w);
      }
    }
  }
  for (const u of units) if (!depth.has(u)) depth.set(u, u.cloud ? -1 : 0);

  const rows = new Map();
  for (const u of units) {
    const d = depth.get(u);
    if (!rows.has(d)) rows.set(d, []);
    rows.get(d).push(u);
  }
  // place row by row; each row is ordered by where its neighbours already
  // sit (barycentre) and centred under them, which keeps links short and
  // uncrossed; alternate units in a row drop by NM_STAGGER
  let y = 0;
  const cx = new Map();
  for (const r of [...rows.keys()].sort((a, b) => a - b)) {
    const row = rows.get(r);
    const bc = new Map(row.map((u) => {
      const ps = [...uadj.get(u)].filter((p) => cx.has(p));
      return [u, ps.length ? ps.reduce((s, p) => s + cx.get(p), 0) / ps.length : null];
    }));
    row.sort((a, b) => (bc.get(a) ?? 1e9) - (bc.get(b) ?? 1e9) || a.id.localeCompare(b.id));
    let x = 0;
    row.forEach((u, j) => { u.x = x; u.dy = (j % 2) * NM_STAGGER; x += u.w + NM_GAPX; });
    const anchored = row.filter((u) => bc.get(u) != null);
    const target = anchored.length ? anchored.reduce((s, u) => s + bc.get(u), 0) / anchored.length : 0;
    const mean = anchored.length
      ? anchored.reduce((s, u) => s + u.x + u.w / 2, 0) / anchored.length
      : (x - NM_GAPX) / 2;
    for (const u of row) {
      u.x += target - mean;
      u.y = y + u.dy;
      cx.set(u, u.x + u.w / 2);
    }
    y += Math.max(...row.map((u) => u.dy + u.h)) + NM_GAPY;
  }
  // the rows are only the seed: devices then settle where their links pull them
  nmForceUnits(units, vm.edges.map((e) => [unitOf.get(e.a), unitOf.get(e.b)]));

  const pos = {};
  for (const u of units) pos[u.id] = { x: u.x + u.w / 2, y: u.y + u.h / 2 };
  const rect = (v, pad = 0) => ({ x0: pos[v.key].x - v.w / 2 - pad, y0: pos[v.key].y - v.h / 2 - pad,
                                  x1: pos[v.key].x + v.w / 2 + pad, y1: pos[v.key].y + v.h / 2 + pad });

  // Relax until nothing moves:
  //  - no flat links: push the lower end of any link shallower than the
  //    minimum angle further down;
  //  - no link runs underneath a device it doesn't touch (it would look
  //    connected): slide that device sideways, clear of the line;
  //  - devices that now overlap push each other down.
  const tan = Math.tan(NM_MIN_ANGLE * Math.PI / 180);
  const slides = new Map();          // key -> sideways moves so far
  for (let it = 0; it < 80; it++) {
    let moved = false;
    for (const e of vm.edges) {
      const pa = pos[e.a], pb = pos[e.b];
      const dx = Math.abs(pb.x - pa.x), dy = Math.abs(pb.y - pa.y);
      const need = Math.max(NM_MIN_DY, dx * tan);
      if (dy + 0.5 >= need) continue;
      const bLower = pb.y > pa.y || (pb.y === pa.y && pb.x >= pa.x);
      pos[bLower ? e.b : e.a].y += need - dy;
      moved = true;
    }
    // a device can sit inside a fan of links leaving a neighbour, so clear
    // them all at once: slide to the nearest spot, either side of any of
    // those lines, where none of them runs underneath. Only a short hop
    // (about its own width), never onto another device, twice at most:
    // chasing a spot that doesn't exist would blow the map up.
    for (const v of vm.nodes.values()) {
      if ((slides.get(v.key) || 0) >= 2) continue;
      const p = pos[v.key];
      const rectAt = (x) => ({ x0: x - v.w / 2 - 8, y0: p.y - v.h / 2 - 8,
                               x1: x + v.w / 2 + 8, y1: p.y + v.h / 2 + 8 });
      const foreign = vm.edges.filter((e) => e.a !== v.key && e.b !== v.key);
      const clearAt = (x) => !foreign.some((e) => nmSegHits(pos[e.a], pos[e.b], rectAt(x)));
      if (clearAt(p.x)) continue;
      const free = (x) => ![...vm.nodes.values()].some((u) => u !== v &&
        nmOverlap(rectAt(x), rect(u)) > 0);
      const reach = v.w + 40;
      const cands = [];
      for (const e of foreign) {
        const A = pos[e.a], B = pos[e.b];
        if (Math.abs(B.y - A.y) < 1) continue;
        const s = (B.x - A.x) / (B.y - A.y);           // x per unit of y
        const xl = A.x + (p.y - A.y) * s;               // the line at the device's height
        const clear = v.w / 2 + 14 + Math.abs(s) * (v.h / 2 + 8);
        cands.push(xl - clear, xl + clear);
      }
      cands.sort((a, b) => Math.abs(a - p.x) - Math.abs(b - p.x));
      const x = cands.find((c) => Math.abs(c - p.x) <= reach && clearAt(c) && free(c));
      if (x === undefined) continue;
      p.x = x;
      slides.set(v.key, (slides.get(v.key) || 0) + 1);
      moved = true;
    }
    const byY = [...vm.nodes.values()].sort((p, q) => rect(p).y0 - rect(q).y0);
    for (let i = 0; i < byY.length; i++)
      for (let j = 0; j < i; j++) {
        const up = rect(byY[j]), dn = rect(byY[i]);
        const ox = Math.min(up.x1, dn.x1) - Math.max(up.x0, dn.x0);
        const oy = up.y1 + 24 - dn.y0;
        if (ox > -24 && oy > 0 && dn.y1 > up.y0) {
          pos[byY[i].key].y += oy;
          moved = true;
        }
      }
    if (!moved) break;
  }
  return pos;
}

function nmEnsurePositions(relayout) {
  const vm = NM_VM;
  for (const k of Object.keys(NM_POS)) if (!vm.nodes.has(k)) delete NM_POS[k];
  const missing = [...vm.nodes.keys()].filter((k) => !NM_POS[k]);
  if (relayout || missing.length === vm.nodes.size) { NM_POS = nmAutoLayout(vm); return true; }
  if (!missing.length) return false;
  // newcomers go to the nearest free spot around a neighbour that's already
  // on the map; everything the user arranged stays put
  const taken = () => [...vm.nodes.values()].filter((u) => NM_POS[u.key]).map((u) => nmRect(u, 14));
  const left = new Set(missing);
  for (let round = 0; left.size && round <= missing.length; round++) {
    let any = false;
    for (const k of [...left]) {
      const v = vm.nodes.get(k);
      const nb = [...vm.adj.get(k)].find((x) => NM_POS[x]);
      if (!nb && round < missing.length && [...left].some((o) => o !== k && [...vm.adj.get(o)].some((x) => NM_POS[x]))) continue;
      const boxes = taken();
      const c = nb ? NM_POS[nb]
        : { x: (Math.min(...boxes.map((b) => b.x0)) + Math.max(...boxes.map((b) => b.x1))) / 2,
            y: Math.max(...boxes.map((b) => b.y1)) + 40 };
      let best = null;
      for (let r = nb ? 120 : 40; !best && r < 4000; r += 50)
        for (const deg of [90, 65, 115, 40, 140, 20, 160, -65, -115, -40, -140, -20, -160, -90]) {
          const p = { x: c.x + r * 1.3 * Math.cos(deg * Math.PI / 180), y: c.y + r * Math.sin(deg * Math.PI / 180) };
          const q = { x0: p.x - v.w / 2, y0: p.y - v.h / 2, x1: p.x + v.w / 2, y1: p.y + v.h / 2 };
          if (!boxes.some((b) => nmOverlap(b, q) > 0)) { best = p; break; }
        }
      NM_POS[k] = best || { x: c.x, y: c.y + 4000 };
      left.delete(k);
      any = true;
    }
    if (!any) break;
  }
  return true;
}

// ----- geometry helpers -----
function nmRect(v, pad = 0) {
  const p = NM_POS[v.key];
  return { x0: p.x - v.w / 2 - pad, y0: p.y - v.h / 2 - pad, x1: p.x + v.w / 2 + pad, y1: p.y + v.h / 2 + pad };
}
function nmOverlap(a, b) {
  const w = Math.min(a.x1, b.x1) - Math.max(a.x0, b.x0);
  const h = Math.min(a.y1, b.y1) - Math.max(a.y0, b.y0);
  return w > 0 && h > 0 ? w * h : 0;
}
function nmSegHits(p, q, r) {    // does segment p-q cross rect r (Liang-Barsky)
  let t0 = 0, t1 = 1;
  const dx = q.x - p.x, dy = q.y - p.y;
  for (const [pp, qq] of [[-dx, p.x - r.x0], [dx, r.x1 - p.x], [-dy, p.y - r.y0], [dy, r.y1 - p.y]]) {
    if (pp === 0) { if (qq < 0) return false; continue; }
    const t = qq / pp;
    if (pp < 0) { if (t > t1) return false; if (t > t0) t0 = t; }
    else { if (t < t0) return false; if (t < t1) t1 = t; }
  }
  return true;
}

// ----- drawing -----
function nmRender() {
  const vm = NM_VM, svg = $("#nm-svg");
  if (!vm) return;
  let lines = "", hits = "", nodesSvg = "", ifl = "", labels = "";

  // the View menu hides kinds of things — only from the drawing; nothing moves
  const shown = new Set([...vm.nodes.values()].filter(nmVisibleNode).map((v) => v.key));
  const edges = vm.edges.filter((e) => shown.has(e.a) && shown.has(e.b) && nmVisibleEdge(e));

  // obstacles for label placement
  const obst = [...vm.nodes.values()].filter((v) => shown.has(v.key)).map((v) => nmRect(v, 4));
  const placed = [];

  // parallel links between the same pair bow apart
  const groups = new Map();
  for (const e of edges) {
    const k = [e.a, e.b].sort().join("\u0000");
    if (!groups.has(k)) groups.set(k, []);
    groups.get(k).push(e);
  }
  const geo = [];
  for (const list of groups.values()) {
    list.forEach((e, i) => {
      const A = NM_POS[e.a], B = NM_POS[e.b];
      const [k0, k1] = [e.a, e.b].sort();
      const P = NM_POS[k0], Q = NM_POS[k1];
      const len = Math.hypot(Q.x - P.x, Q.y - P.y) || 1;
      const off = (i - (list.length - 1) / 2) * 28;
      const C = { x: (P.x + Q.x) / 2 - (Q.y - P.y) / len * off * 2,
                  y: (P.y + Q.y) / 2 + (Q.x - P.x) / len * off * 2 };
      const at = (t) => ({ x: (1 - t) ** 2 * A.x + 2 * t * (1 - t) * C.x + t * t * B.x,
                           y: (1 - t) ** 2 * A.y + 2 * t * (1 - t) * C.y + t * t * B.y });
      const d = `M${A.x.toFixed(1)},${A.y.toFixed(1)} Q${C.x.toFixed(1)},${C.y.toFixed(1)} ${B.x.toFixed(1)},${B.y.toFixed(1)}`;
      geo.push({ e, A, B, at, d, segs: [[A, B]] });
    });
  }

  const nodeOff = (k) => { const n = vm.nodes.get(k).n; return n.managed && !n.online && !n.deactivated; };
  // a clicked device: its links and the devices at their other ends stand
  // out (in a second colour), everything else steps back
  const focus = NM_SEL?.type === "node" && shown.has(NM_SEL.id) ? NM_SEL.id : null;
  const nbKeys = new Set(), nbEdges = new Set();
  if (focus) for (const e of edges) {
    if (e.a === focus || e.b === focus) { nbEdges.add(e.id); nbKeys.add(e.a === focus ? e.b : e.a); }
  }
  const edgeCls = (e) => !focus ? "" : nbEdges.has(e.id) ? " nb" : " faded";
  for (const g of geo) {
    const { e, d } = g;
    const sel = NM_SEL?.type === "edge" && NM_SEL.id === e.id;
    const off = nodeOff(e.a) || nodeOff(e.b);
    if (e.pipe) {
      // a tube: thick casing, hollow core; wider the more it carries
      const w = nmPipeWidth(e);
      lines += `<path d="${d}" class="nm-edge nm-pipe ${e.kind}${off ? " off" : ""}${sel ? " sel" : ""}${edgeCls(e)}" style="stroke-width:${w}"/>
        <path d="${d}" class="nm-pipe-core${edgeCls(e)}" style="stroke-width:${Math.max(1.5, w - 4)}"/>`;
    } else {
      lines += `<path d="${d}" class="nm-edge ${e.kind}${off ? " off" : ""}${sel ? " sel" : ""}${edgeCls(e)}"/>`;
    }
    hits += `<path d="${d}" class="nm-hit" data-nm-edge="${esc(e.id)}"${e.pipe ? ` style="stroke-width:${nmPipeWidth(e) + 10}"` : ""}><title>${esc(nmEdgeTitle(e))}</title></path>`;
  }

  // subnet labels: a vertical stack beside the link, on the side the line
  // isn't on, at the spot along it that hits the fewest devices, lines and
  // other labels. A crowded spot pushes the stack further out, with a
  // leader line back to its link.
  const chords = geo.flatMap((g) => g.segs.map(([P, Q]) => [P, Q, g.e.id]));
  if (NM_OPT.subnets) {
    const withLabels = geo.filter((g) => g.e.labels?.length || g.e.pipe)
      .sort((a, b) => b.e.labels.length - a.e.labels.length);
    for (const g of withLabels) {
      const all = g.e.pipe ? nmPipeLines(g.e) : g.e.labels;
      // a pipe gets one short tag; right-click it for the full list
      const rows = g.e.pipe ? [nmPipeTag(g.e)]
        : all.length > NM_MAX_LABELS
        ? [...all.slice(0, NM_MAX_LABELS - 1), `+${all.length - NM_MAX_LABELS + 1} more…`] : all;
      const w = Math.max(...rows.map((s) => s.length)) * 6.3 + 10;
      const h = rows.length * 13 + 6;
      const [sa, sb] = [g.at(0.45), g.at(0.55)];          // the stretch where the stack sits
      const slope = (sb.y - sa.y) * (sb.x - sa.x);   // >0: "\"  <0: "/"
      const quads = slope > 0 ? ["NE", "SW"] : slope < 0 ? ["NW", "SE"] : ["NE", "NW", "SE", "SW"];
      let best = null;
      for (const d of [7, 34, 64]) {
        for (const t of [0.5, 0.4, 0.6, 0.3, 0.7, 0.22, 0.78]) {
          const p = g.at(t);
          for (const q of quads) {
            const x0 = q.endsWith("E") ? p.x + d : p.x - d - w;
            const y0 = q.startsWith("N") ? p.y - d - h : p.y + d;
            const r = { x0, y0, x1: x0 + w, y1: y0 + h };
            let score = Math.abs(t - 0.5) * 300 + (d - 7) * 4.5;
            for (const o of obst) score += nmOverlap(r, o) * 3;
            for (const o of placed) score += nmOverlap(r, o) * 3;
            for (const [P, Q, id] of chords) if (id !== g.e.id && nmSegHits(P, Q, r)) score += 500;
            if (!best || score < best.score) best = { score, r, p, q, d };
          }
        }
      }
      placed.push(best.r);
      const { r, p, q } = best;
      const cx = q.endsWith("E") ? r.x0 : r.x1, cy = q.startsWith("N") ? r.y1 : r.y0;
      labels += `<g class="nm-lbl${edgeCls(g.e)}" data-nm-edge="${esc(g.e.id)}"><title>${esc(all.join("\n"))}</title>
        ${best.d > 7 ? `<line x1="${p.x.toFixed(1)}" y1="${p.y.toFixed(1)}" x2="${cx.toFixed(1)}" y2="${cy.toFixed(1)}" class="nm-leader"/>` : ""}
        <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="2.6"/>
        <rect x="${r.x0.toFixed(1)}" y="${r.y0.toFixed(1)}" width="${w.toFixed(1)}" height="${h}" rx="3"/>
        <text x="${(r.x0 + 5).toFixed(1)}" y="${(r.y0 + 14).toFixed(1)}">${rows.map((s, i) =>
          `<tspan x="${(r.x0 + 5).toFixed(1)}" dy="${i ? 13 : 0}">${esc(s)}</tspan>`).join("")}</text></g>`;
    }
  }

  // interface names just outside each end's box, nudged along/across the
  // link to a free spot; where several links leave a device together and
  // there's no room, the name is dropped (the link's tooltip still has it)
  if (NM_OPT.ifnames) {
    for (const g of geo) {
      const { e, A, B, at } = g;
      const len = Math.hypot(B.x - A.x, B.y - A.y) || 1;
      const nx = -(B.y - A.y) / len, ny = (B.x - A.x) / len;
      for (const [key, name, from] of [[e.a, e.a_if, 0], [e.b, e.b_if, 1]]) {
        if (!name) continue;
        const nr = nmRect(vm.nodes.get(key), 3);
        let t = 0;
        for (; t < 0.5; t += 0.02) {
          const p = at(from ? 1 - t : t);
          if (p.x < nr.x0 || p.x > nr.x1 || p.y < nr.y0 || p.y > nr.y1) break;
        }
        const w = name.length * 6 + 4;
        let best = null;
        for (const dt of [0.035, 0.075, 0.12]) {
          const tt = Math.min(0.45, t + dt);
          const c = at(from ? 1 - tt : tt);
          for (const o of [0, 10, -10]) {
            const x = c.x + nx * o, y = c.y + ny * o;
            const r = { x0: x - w / 2, y0: y - 7, x1: x + w / 2, y1: y + 6 };
            let clash = 0;
            for (const ob of obst) clash += nmOverlap(r, ob);
            for (const ob of placed) clash += nmOverlap(r, ob);
            const score = clash * 3 + dt * 200 + Math.abs(o) * 3;
            if (!best || score < best.score) best = { score, clash, r, x, y };
          }
        }
        if (best.clash > 0.35 * w * 13) continue;
        placed.push(best.r);
        ifl += `<text x="${best.x.toFixed(1)}" y="${(best.y + 3.5).toFixed(1)}" class="nm-if">${esc(name)}</text>`;
      }
    }
  }

  for (const v of vm.nodes.values()) {
    if (!shown.has(v.key)) continue;
    const p = NM_POS[v.key], st = NM_STYLE[v.kind], n = v.n;
    const off = n.managed && !n.online && !n.deactivated;
    const sel = NM_SEL?.type === "node" && NM_SEL.id === v.key;
    const tip = [v.title, v.host !== v.title ? v.host : "", v.sub, ...(v.nets?.length > 1 ? v.nets : []),
                 ...(n.detail || []).slice(0, 12),
                 off ? (n.stale ? "UNREACHABLE — showing last-known links: " : "UNREACHABLE: ") + (n.error || "") : n.deactivated ? "deactivated on the Devices tab" : ""]
      .filter(Boolean).join("\n");
    const rel = !focus || v.key === focus ? "" : nbKeys.has(v.key) ? " nb" : " faded";
    nodesSvg += `<g data-nm-node="${esc(v.key)}" class="nm-node${sel ? " sel" : ""}${rel}${NM_MULTI.has(v.key) ? " multi" : ""}">
      <title>${esc(tip)}</title>
      <rect x="${p.x - v.w / 2}" y="${p.y - v.h / 2}" width="${v.w}" height="${v.h}" rx="${st.rx}"
        class="nm-shape k-${v.kind}${off ? " off" : n.deactivated ? " idle" : ""}${!n.managed && v.kind !== "lan" && v.kind !== "cloud" ? " unmon" : ""}" stroke-width="${sel ? 3 : n.managed ? 2 : 1.5}"
        ${st.dash || n.stale ? `stroke-dasharray="${st.dash || "5,3"}"` : ""}/>
      <text x="${p.x}" y="${p.y + (v.sub ? -3 : 4.5)}" class="nm-title">${esc(v.title)}</text>
      ${v.sub ? `<text x="${p.x}" y="${p.y + 13}" class="nm-sub">${esc(v.sub.length > 44 ? v.sub.slice(0, 43) + "…" : v.sub)}</text>` : ""}
      ${n.managed ? `<circle cx="${p.x + v.w / 2 - 7}" cy="${p.y - v.h / 2 + 7}" r="3.5" class="nm-led ${n.deactivated ? "idle" : n.online ? "on" : n.stale ? "stale" : "off"}"/>` : ""}
    </g>`;
  }

  svg.innerHTML = `<g id="nm-vp" transform="translate(${NM_VIEW.x},${NM_VIEW.y}) scale(${NM_VIEW.k})">${lines}${hits}${nodesSvg}${ifl}${labels}` +
    `<rect id="nm-box" class="nm-box" style="display:none"/></g>`;
}
// ----- View menu: which kinds of things are drawn (per browser) -----
const NM_VIEW_OPTS = [
  ["links", "physical links", "CDP/LLDP neighbours and the pipes they form"],
  ["l3", "shared-subnet links", "two devices on one subnet without a CDP/LLDP adjacency (dashed)"],
  ["segments", "segments", "subnets shared by 3+ devices: the bubbles and their spokes"],
  ["clouds", "clouds", "default routes and DHCP upstreams leaving the map"],
  ["unmanaged", "unmonitored devices", "neighbours the app doesn't log in to (radios, APs, hosts)"],
  ["phones", "phones", "desk phones seen on the switch ports"],
  ["subnets", "subnet labels", "the subnets written beside each link"],
  ["ifnames", "interface names", "port names at each end of a link"],
];
function nmVisibleNode(v) {
  if (v.kind === "lan") return NM_OPT.segments;
  if (v.kind === "cloud") return NM_OPT.clouds;
  if (v.kind === "phone") return NM_OPT.phones;
  return v.n.managed || NM_OPT.unmanaged;
}
function nmVisibleEdge(e) {
  return e.kind === "member" ? NM_OPT.segments : e.kind === "l3" ? NM_OPT.l3 : NM_OPT.links;
}
(() => {
  try { Object.assign(NM_OPT, JSON.parse(localStorage.getItem("retro_map_view")) || {}); } catch {}
  $("#nm-view-menu").innerHTML = NM_VIEW_OPTS.map(([k, label, tip]) =>
    `<label class="checkbox" title="${esc(tip)}"><input type="checkbox" data-nmview="${k}" ${NM_OPT[k] ? "checked" : ""}> ${esc(label)}</label>`).join("") +
    `<div class="btn-row"><button class="small" data-nmview-all>show everything</button></div>`;
  const save = () => { try { localStorage.setItem("retro_map_view", JSON.stringify(NM_OPT)); } catch {} };
  $$("#nm-view-menu [data-nmview]").forEach((cb) => cb.addEventListener("change", () => {
    NM_OPT[cb.dataset.nmview] = cb.checked;
    save();
    nmRender();
    $("#nm-view").classList.toggle("filtered", NM_VIEW_OPTS.some(([k]) => !NM_OPT[k]));
  }));
  $("#nm-view-menu [data-nmview-all]").addEventListener("click", () => {
    NM_VIEW_OPTS.forEach(([k]) => (NM_OPT[k] = true));
    $$("#nm-view-menu [data-nmview]").forEach((cb) => (cb.checked = true));
    save();
    nmRender();
    $("#nm-view").classList.remove("filtered");
  });
  $("#nm-view").classList.toggle("filtered", NM_VIEW_OPTS.some(([k]) => !NM_OPT[k]));
  $("#nm-view").addEventListener("click", (ev) => {
    ev.stopPropagation();
    $("#nm-view-menu").hidden = !$("#nm-view-menu").hidden;
  });
  document.addEventListener("pointerdown", (ev) => {
    if (!ev.target.closest?.("#nm-view-menu, #nm-view")) $("#nm-view-menu").hidden = true;
  });
})();

function nmEdgeTitle(e) {
  const t = (k) => NM_VM.nodes.get(k)?.title || k;
  if (e.pipe) return `${t(e.a)} ↔ ${t(e.b)} — ${nmPipeTag(e)}\n${nmPipeLines(e).slice(0, 20).join("\n")}` +
    "\n(right-click for the full list)";
  return `${t(e.a)}${e.a_if ? " " + e.a_if : ""} ↔ ${t(e.b)}${e.b_if ? " " + e.b_if : ""}` +
    (e.labels?.length ? "\n" + e.labels.join("\n") : "");
}

// ----- pipes: bundled links / many networks on one path -----
// networks a pipe carries: its links' subnets, plus those of a folded
// shared-segment bubble at either end
function nmPipeNets(e) {
  const lan = [e.a, e.b].map((k) => NM_VM.nodes.get(k)).find((v) => v?.nets?.length > 1);
  return [...new Set([...(e.labels || []), ...(lan ? lan.nets : [])])];
}
function nmPipeTag(e) {
  const n = e.parts.length, nets = nmPipeNets(e).length;
  return [n > 1 ? `${n} links` : "", nets ? `${nets} network${nets === 1 ? "" : "s"}` : ""]
    .filter(Boolean).join(" · ");
}
function nmPipeLines(e) {
  const t = (k) => NM_VM.nodes.get(k)?.title || k;
  return [...e.parts.map((p) => `${t(p.a)} ${p.a_if || "?"} ↔ ${t(p.b)} ${p.b_if || "?"}`),
          ...nmPipeNets(e)];
}
function nmPipeWidth(e) {
  const n = Math.max(e.parts.length, nmPipeNets(e).length);
  return Math.min(16, 6 + 2 * Math.log2(n));
}

function nmApplyView() {
  const vp = $("#nm-vp");
  if (vp) vp.setAttribute("transform", `translate(${NM_VIEW.x},${NM_VIEW.y}) scale(${NM_VIEW.k})`);
}

function nmFit() {
  const svg = $("#nm-svg");
  if (!NM_VM || !NM_VM.nodes.size) return;
  let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
  for (const r of [...NM_VM.nodes.values()].map((v) => nmRect(v))) {
    x0 = Math.min(x0, r.x0); y0 = Math.min(y0, r.y0); x1 = Math.max(x1, r.x1); y1 = Math.max(y1, r.y1);
  }
  const W = svg.clientWidth || 1000, H = svg.clientHeight || 640;
  const k = Math.min(1.4, (W - 60) / (x1 - x0 || 1), (H - 60) / (y1 - y0 || 1));
  NM_VIEW = { k, x: (W - (x1 - x0) * k) / 2 - x0 * k, y: (H - (y1 - y0) * k) / 2 - y0 * k };
  nmApplyView();
}

function nmSaveSoon() {
  clearTimeout(NM_SAVE_T);
  NM_SAVE_T = setTimeout(() =>
    api("/api/netmap/layout", { body: { positions: NM_POS } })
      .catch((e) => toast("couldn't save the map layout: " + e.message, true)), 700);
}

function nmStatus() {
  const el = $("#nm-status");
  if (!NM?.graph) { el.textContent = ""; return; }
  const vm = NM_VM;
  const managed = [...vm.nodes.values()].filter((v) => v.n.managed && !v.n.deactivated);
  const down = managed.filter((v) => !v.n.online);
  const ago = NM.discovered_at ? fmtAgo(Date.now() / 1000 - NM.discovered_at) + " ago" : "never";
  el.innerHTML = `discovered ${esc(ago)}${NM.took_sec != null ? ` (took ${NM.took_sec} s)` : ""} · ` +
    `${vm.nodes.size} nodes, ${managed.length} monitored` +
    (down.length ? ` · <b class="bad">unreachable: ${down.map((v) => esc(v.title)).join(", ")}</b>` : "") +
    (NM.graph.unifi_error ? ` · <span class="bad">UniFi: ${esc(NM.graph.unifi_error)}</span>` : "");
}

function nmDetail() {
  const box = $("#nm-detail");
  if (!NM_SEL || !NM_VM) { box.hidden = true; return; }
  let html = "";
  if (NM_SEL.type === "node") {
    const v = NM_VM.nodes.get(NM_SEL.id);
    if (!v) { box.hidden = true; return; }
    const n = v.n;
    const row = (k, val) => val ? `<tr><th>${k}</th><td>${val}</td></tr>` : "";
    const links = NM_VM.edges.filter((e) => e.a === v.key || e.b === v.key)
      .flatMap((e) => e.pipe ? e.parts : [e]).map((e) => {
      const mine = e.a === v.key ? e.a_if : e.b_if, other = e.a === v.key ? e.b : e.a;
      const theirs = e.a === v.key ? e.b_if : e.a_if;
      return `<tr><td>${esc(mine || "")}</td><td>→ ${esc(NM_VM.nodes.get(other).title)}${theirs ? " " + esc(theirs) : ""}</td>
        <td class="dim">${esc((e.labels || []).join(", "))}</td></tr>`;
    }).join("");
    html = `<h3>${esc(v.title)} <span class="dim">${esc(v.host !== v.title ? v.host : "")}</span></h3>
      <div class="nm-detail-grid"><table class="kv">
        ${row("Status", n.deactivated ? "deactivated on the Devices tab" : n.managed ? (n.online ? `<span class="ok">monitored, reachable</span>` : `<span class="bad">unreachable${n.stale ? " (last-known links shown)" : ""}</span>${n.error ? "<br><span class='dim'>" + esc(n.error) + "</span>" : ""}`) : v.kind === "cloud" ? "outside our view" : "discovered neighbour (not monitored)")}
        ${row("Platform", esc(n.platform || ""))}
        ${v.nets?.length > 1 ? row("Networks", v.nets.map(esc).join("<br>")) : ""}
        ${row("Addresses", (n.detail || []).map(esc).join("<br>"))}
      </table>
      ${links ? `<table class="kv"><tr><th colspan="3">Links</th></tr>${links}</table>` : ""}</div>
      <div class="btn-row">
        ${n.managed && !n.deactivated ? `<button class="small accent" data-nmdash="${esc(n.device_id || v.key)}">Open dashboard</button>` : ""}
      </div>`;
  } else {
    const e = NM_VM.edges.find((x) => x.id === NM_SEL.id);
    if (!e) { box.hidden = true; return; }
    html = nmEdgeHtml(e);
  }
  box.innerHTML = html;
  box.hidden = false;
  box.querySelectorAll("[data-nmdash]").forEach((b) => b.addEventListener("click", () => nmOpenDash(b.dataset.nmdash)));
}
// the right-click popup: nmPopup(x, y, {type, id}) opens, nmPopup() closes
function nmPopup(x, y, what) {
  $("#nm-pop")?.remove();
  if (!what || !NM_VM) return;
  let html;
  if (what.type === "edge") {
    const e = NM_VM.edges.find((k) => k.id === what.id);
    if (!e) return;
    html = nmEdgeHtml(e);
  } else {
    const v = NM_VM.nodes.get(what.id);
    if (!v) return;
    const n = v.n;
    const links = NM_VM.edges.filter((e) => e.a === v.key || e.b === v.key)
      .flatMap((e) => e.pipe ? e.parts : [e]);
    html = `<h3>${esc(v.title)} <span class="dim">${esc(v.host !== v.title ? v.host : "")}</span></h3>
      ${v.sub ? `<div class="dim">${esc(v.sub)}</div>` : ""}
      ${v.nets?.length ? `<table class="kv"><tr><th>${v.nets.length} network${v.nets.length === 1 ? "" : "s"}</th></tr>
        <tr><td class="nm-nets">${v.nets.map(esc).join("<br>")}</td></tr></table>` : ""}
      ${(n.detail || []).length ? `<div class="nm-nets">${n.detail.map(esc).join("<br>")}</div>` : ""}
      <table class="kv"><tr><th colspan="2">${links.length} link${links.length === 1 ? "" : "s"}</th></tr>
        ${links.map((e) => {
          const mine = e.a === v.key ? e.a_if : e.b_if, other = e.a === v.key ? e.b : e.a;
          const theirs = e.a === v.key ? e.b_if : e.a_if;
          return `<tr><td>${esc(mine || "")}</td><td>→ ${esc(NM_VM.nodes.get(other)?.title || other)} ${esc(theirs || "")}
            ${e.labels?.length ? `<span class="dim">${e.labels.map(esc).join(", ")}</span>` : ""}</td></tr>`;
        }).join("")}</table>`;
  }
  const pop = document.createElement("div");
  pop.id = "nm-pop";
  pop.className = "nm-pop";
  pop.innerHTML = html + `<div class="hint" style="margin:6px 0 0">Esc or click anywhere to close</div>`;
  (document.fullscreenElement || document.body).appendChild(pop);   // visible in full screen too
  const r = pop.getBoundingClientRect();
  pop.style.left = Math.max(8, Math.min(x + 12, innerWidth - r.width - 8)) + "px";
  pop.style.top = Math.max(8, Math.min(y + 12, innerHeight - r.height - 8)) + "px";
}
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") nmPopup(); });
document.addEventListener("pointerdown", (ev) => {
  if (!ev.target.closest?.("#nm-pop")) nmPopup();
});

const NM_EDGE_KIND = { link: "physical link", l3: "shared subnet (no CDP/LLDP adjacency seen)",
                       member: "member of a shared segment" };

// one link or pipe, for the detail panel and the right-click popup
function nmEdgeHtml(e) {
  const t = (k) => esc(NM_VM.nodes.get(k).title);
  if (!e.pipe)
    return `<h3>${t(e.a)} <span class="dim">${esc(e.a_if || "")}</span> ↔ ${t(e.b)} <span class="dim">${esc(e.b_if || "")}</span></h3>
      <table class="kv">
        <tr><th>Kind</th><td>${NM_EDGE_KIND[e.kind] || esc(e.kind)}</td></tr>
        <tr><th>Seen by</th><td>${esc((e.via || []).join(", ") || "—")}</td></tr>
        <tr><th>Subnets</th><td>${(e.labels || []).map(esc).join("<br>") || "—"}</td></tr>
      </table>`;
  const nets = nmPipeNets(e);
  return `<h3>${t(e.a)} ↔ ${t(e.b)} <span class="dim">${esc(nmPipeTag(e))}</span></h3>
    <table class="kv">
      <tr><th colspan="3">${e.parts.length} link${e.parts.length === 1 ? "" : "s"}</th></tr>
      ${e.parts.map((p) => {
        // which link carries what — only worth saying when there are several
        const ls = e.parts.length > 1 ? p.labels || [] : [];
        const carried = ls.length > 3 ? `${ls.slice(0, 3).map(esc).join(", ")} +${ls.length - 3}` : ls.map(esc).join(", ");
        return `<tr><td>${t(p.a)} ${esc(p.a_if || "")}</td><td>↔ ${t(p.b)} ${esc(p.b_if || "")}</td>
          <td class="dim">${NM_EDGE_KIND[p.kind] || esc(p.kind)}${carried ? " · " + carried : ""}</td></tr>`;
      }).join("")}
    </table>
    ${nets.length ? `<table class="kv"><tr><th>${nets.length} network${nets.length === 1 ? "" : "s"}</th></tr>
      <tr><td class="nm-nets">${nets.map(esc).join("<br>")}</td></tr></table>` : ""}`;
}

function nmOpenDash(devId) {
  if (!DEVICES.some((d) => d.id === devId)) return;
  DEVICE = devId;
  $("#device-select").value = devId;
  $("#device-select").dispatchEvent(new Event("change"));
  $$("#tabs button").find((b) => b.dataset.tab === "dashboard" && b.style.display !== "none")?.click();
}

function nmRebuild(relayout) {
  const svg = $("#nm-svg");
  if (!NM?.graph) {
    NM_VM = null;
    svg.innerHTML = `<text x="24" y="44" class="nm-empty">No map yet — press Discover to interrogate every configured device.</text>`;
    nmStatus();
    return;
  }
  NM_VM = nmModel();
  if (NM_SEL && !(NM_SEL.type === "node" ? NM_VM.nodes.has(NM_SEL.id) : NM_VM.edges.some((e) => e.id === NM_SEL.id)))
    NM_SEL = null;
  const changed = nmEnsurePositions(relayout);
  nmRender();
  if (!NM_FITTED || relayout) { nmFit(); NM_FITTED = true; }
  if (changed) nmSaveSoon();
  nmStatus();
  nmDetail();
}

async function loadNetmap() {
  if (!NM) {                       // the stored map; Discover re-reads devices
    NM = await api("/api/netmap");
    NM_POS = NM.positions || {};
  }
  nmRebuild(false);
}

// ----- interaction: drag devices, pan, zoom, select -----
// Left button: move a device or, on empty background, draw a box to select several devices (Shift adds);
// drag any selected device and they all move. Middle button (or Space +
// left) pans from anywhere. Wheel zooms.
const NM_MULTI = new Set();     // devices picked with the box / Shift+click
(() => {
  const svg = $("#nm-svg");
  let drag = null, raf = 0, lastClick = null, spaceDown = false;
  const typing = (ev) => ev.target.closest?.("input, textarea, select");
  document.addEventListener("keydown", (ev) => {
    if (ev.code === "Space" && !typing(ev) && $("#tab-netmap").classList.contains("active")) {
      spaceDown = true;
      if (ev.target === document.body) ev.preventDefault();   // don't scroll the page
    }
    if (ev.key === "Escape" && NM_MULTI.size && !typing(ev)) { NM_MULTI.clear(); nmRender(); }
  });
  document.addEventListener("keyup", (ev) => { if (ev.code === "Space") spaceDown = false; });
  const world = (ev) => {
    const r = svg.getBoundingClientRect();
    return { x: (ev.clientX - r.left - NM_VIEW.x) / NM_VIEW.k, y: (ev.clientY - r.top - NM_VIEW.y) / NM_VIEW.k };
  };
  const redraw = () => { if (!raf) raf = requestAnimationFrame(() => { raf = 0; nmRender(); }); };
  svg.addEventListener("mousedown", (ev) => { if (ev.button === 1) ev.preventDefault(); });   // no autoscroll
  svg.addEventListener("pointerdown", (ev) => {
    if (!NM_VM) return;
    if (ev.button === 1 || (ev.button === 0 && spaceDown)) {
      ev.preventDefault();
      drag = { type: "pan", middle: true, sx: ev.clientX, sy: ev.clientY, view: { ...NM_VIEW },
               moved: false, px: ev.clientX, py: ev.clientY };
      svg.setPointerCapture(ev.pointerId);
      svg.classList.add("grabbing");
      return;
    }
    if (ev.button !== 0) return;
    const g = ev.target.closest("[data-nm-node],[data-nm-edge]");
    const w = world(ev);
    if (g?.dataset.nmNode !== undefined) {
      const k = g.dataset.nmNode;
      if (ev.shiftKey) {                       // Shift+click: add to / take out of the selection
        if (NM_MULTI.has(k)) NM_MULTI.delete(k); else NM_MULTI.add(k);
        nmRender();
        return;
      }
      if (NM_MULTI.has(k) && NM_MULTI.size > 1) {
        // one of a selection: they all move
        const keys = [...NM_MULTI].filter((x) => NM_POS[x]);
        drag = { type: "node", id: k, w, multi: true,
                 orig: new Map(keys.map((x) => [x, { ...NM_POS[x] }])) };
      } else {
        drag = { type: "node", id: k, w, orig: new Map([[k, { ...NM_POS[k] }]]) };
      }
    } else if (g?.dataset.nmEdge !== undefined) {
      drag = { type: "edge", id: g.dataset.nmEdge, w };
    } else {
      drag = { type: "box", w, add: ev.shiftKey };   // empty background: a selection box
    }
    drag.moved = false;
    drag.px = ev.clientX; drag.py = ev.clientY;
    svg.setPointerCapture(ev.pointerId);
    svg.classList.add("grabbing");
  });
  svg.addEventListener("pointermove", (ev) => {
    if (!drag) return;
    if (!drag.moved && Math.hypot(ev.clientX - drag.px, ev.clientY - drag.py) < 4) return;
    drag.moved = true;
    if (drag.type === "box") {
      const w = world(ev), r = $("#nm-box");
      if (r) {
        r.setAttribute("x", Math.min(w.x, drag.w.x)); r.setAttribute("y", Math.min(w.y, drag.w.y));
        r.setAttribute("width", Math.abs(w.x - drag.w.x)); r.setAttribute("height", Math.abs(w.y - drag.w.y));
        r.style.display = "";
      }
      drag.w1 = w;
    } else if (drag.type === "pan") {
      NM_VIEW.x = drag.view.x + ev.clientX - drag.sx;
      NM_VIEW.y = drag.view.y + ev.clientY - drag.sy;
      nmApplyView();
    } else if (drag.orig) {
      const w = world(ev), dx = w.x - drag.w.x, dy = w.y - drag.w.y;
      for (const [k, p] of drag.orig) NM_POS[k] = { x: p.x + dx, y: p.y + dy };
      redraw();
    }
  });
  const end = () => {
    if (!drag) return;
    const d = drag;
    drag = null;
    svg.classList.remove("grabbing");
    if (d.middle) return;                             // a middle click/drag only ever pans
    if (d.type === "box") {
      if (d.moved && d.w1) {                          // select what the box covers
        const x0 = Math.min(d.w.x, d.w1.x), x1 = Math.max(d.w.x, d.w1.x);
        const y0 = Math.min(d.w.y, d.w1.y), y1 = Math.max(d.w.y, d.w1.y);
        if (!d.add) NM_MULTI.clear();
        for (const v of NM_VM.nodes.values()) {
          const q = NM_POS[v.key];
          if (q && nmVisibleNode(v) && q.x >= x0 && q.x <= x1 && q.y >= y0 && q.y <= y1) NM_MULTI.add(v.key);
        }
        if (NM_MULTI.size) toast(`${NM_MULTI.size} selected — drag any of them to move them together (Esc clears)`);
      } else {
        NM_MULTI.clear();                             // a click on empty space
        NM_SEL = null;
        nmDetail();
      }
      nmRender();
      return;
    }
    if (d.moved) { if (d.orig) nmSaveSoon(); return; }
    // a click, not a drag. Two on the same monitored device in quick
    // succession = a double-click: its dashboard. (Counted here because the
    // map redraws on every pointerup, so the browser's own click/dblclick
    // never fire — the element that was pressed is gone by then.)
    const now = Date.now();
    if (d.type === "node" && lastClick?.id === d.id && now - lastClick.t < 450) {
      lastClick = null;
      const n = NM_VM.nodes.get(d.id)?.n;
      if (n?.managed) { nmOpenDash(n.device_id || n.key); return; }
    }
    lastClick = d.type === "node" ? { id: d.id, t: now } : null;
    if (!d.multi) NM_MULTI.clear();                   // a plain click picks just the one
    NM_SEL = d.type === "node" ? { type: "node", id: d.id }
      : d.type === "edge" ? { type: "edge", id: d.id } : null;
    nmRender();
    nmDetail();
  };
  svg.addEventListener("pointerup", end);
  svg.addEventListener("pointercancel", end);
  // right-click a link, pipe or device: a popup with everything it carries
  svg.addEventListener("contextmenu", (ev) => {
    const g = ev.target.closest("[data-nm-node],[data-nm-edge]");
    if (!g || !NM_VM) return;                       // the background keeps the browser menu
    ev.preventDefault();
    nmPopup(ev.clientX, ev.clientY, g.dataset.nmNode !== undefined
      ? { type: "node", id: g.dataset.nmNode } : { type: "edge", id: g.dataset.nmEdge });
  });
  svg.addEventListener("pointerdown", () => nmPopup());
  svg.addEventListener("wheel", () => nmPopup(), { passive: true });
  svg.addEventListener("wheel", (ev) => {
    if (!NM_VM) return;
    ev.preventDefault();
    const r = svg.getBoundingClientRect();
    const sx = ev.clientX - r.left, sy = ev.clientY - r.top;
    const k = Math.min(3, Math.max(0.12, NM_VIEW.k * Math.exp(-ev.deltaY * 0.0015)));
    NM_VIEW.x = sx - (sx - NM_VIEW.x) * k / NM_VIEW.k;
    NM_VIEW.y = sy - (sy - NM_VIEW.y) * k / NM_VIEW.k;
    NM_VIEW.k = k;
    nmApplyView();
  }, { passive: false });
})();

$("#nm-refresh").addEventListener("click", (e) =>
  busy(e.target, async () => {
    $("#nm-status").textContent = "discovering — every device is being interrogated in parallel…";
    try {
      const d = await api("/api/netmap/refresh", { body: {} });
      NM = d;
      NM_POS = d.positions || {};
      nmRebuild(false);
      toast(`map discovered in ${d.took_sec} s`);
    } catch (err) { nmStatus(); throw err; }
  }));
$("#nm-relayout").addEventListener("click", () => {
  if (!NM?.graph) return;
  if (!confirm("Discard the saved positions and lay the map out automatically?")) return;
  nmRebuild(true);
});
$("#nm-fit").addEventListener("click", nmFit);

// ----- full screen: the map alone. The panel is what goes full screen (so
// the details card and popups come along), but CSS hides everything except
// the map and shrinks the toolbar to find / View / Fit / Exit floating over it -----
function nmToggleFull() {
  if (document.fullscreenElement) document.exitFullscreen().catch(() => {});
  else $("#nm-panel").requestFullscreen?.().catch((e) => toast("full screen isn't allowed here: " + e.message, true));
}
$("#nm-full").addEventListener("click", nmToggleFull);
document.addEventListener("keydown", (ev) => {
  if ((ev.key === "f" || ev.key === "F") && !ev.ctrlKey && !ev.metaKey && !ev.altKey &&
      $("#tab-netmap").classList.contains("active") && !ev.target.closest?.("input, textarea, select, dialog")) {
    ev.preventDefault();
    nmToggleFull();
  }
});
document.addEventListener("fullscreenchange", () => {
  const full = document.fullscreenElement === $("#nm-panel");
  $("#nm-full").innerHTML = full ? "&#x2715; Exit" : "&#x26F6; Full screen";
  // only the full-screen element is drawn: bring the messages and any open
  // popup along (and put them back after)
  const host = full ? $("#nm-panel") : document.body;
  host.appendChild($("#toast"));
  const pop = $("#nm-pop");
  if (pop) host.appendChild(pop);
});
// keep what's in the middle of the map in the middle when the map changes
// size (full screen, window resize): shift the view by half the difference
(() => {
  const svg = $("#nm-svg");
  let w = 0, h = 0;
  new ResizeObserver(() => {
    const nw = svg.clientWidth, nh = svg.clientHeight;
    if (w && h && nw && nh && (nw !== w || nh !== h)) {
      NM_VIEW.x += (nw - w) / 2;
      NM_VIEW.y += (nh - h) / 2;
      nmApplyView();
    }
    if (nw && nh) { w = nw; h = nh; }
  }).observe(svg);
})();
$("#nm-find").addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || !NM_VM) return;
  const q = e.target.value.trim().toLowerCase();
  if (!q) return;
  const v = [...NM_VM.nodes.values()].find((x) =>
    [x.title, x.host, ...(x.n.ips || []), ...(x.nets || [])]
      .some((s) => String(s || "").toLowerCase().includes(q)));
  if (!v) return toast("nothing on the map matches " + q, true);
  nmFocus(v.key);
});

// centre the map on a device and select it
function nmFocus(key) {
  const svg = $("#nm-svg"), p = NM_POS[key];
  if (!p) return;
  NM_VIEW.k = Math.max(NM_VIEW.k, 0.9);
  NM_VIEW.x = svg.clientWidth / 2 - p.x * NM_VIEW.k;
  NM_VIEW.y = svg.clientHeight / 2 - p.y * NM_VIEW.k;
  NM_SEL = { type: "node", id: key };
  nmRender();
  nmDetail();
}
