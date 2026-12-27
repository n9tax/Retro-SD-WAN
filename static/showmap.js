"use strict";
// The show map (/map): the floor plan, every table lit like its line's tile on
// the dashboard, and the editor for it. Units are inches, y runs down.
const $ = (s) => document.querySelector(s), $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const svg = $("#sm");
let MAPS = [], MAP = null, LIVE = null;
let CODE = null, OLD = false;           // which version of this page the server has; OLD: not this one any more
let EDIT = false, DIRTY = false, TOOL = "select", VIEW = null;
let SEL = new Set();                    // "t:<id>" table, "p:<id>" pod name, "w:<n>" wall, "x:<n>" text,
                                        // "n:<id>" NID, block or rack, "c:<id>" cable
let WIRES = new URLSearchParams(location.search).has("wiring") || localStorage.getItem("retro_wiring") === "1";
let WIRED = null;                       // Wiring.trace() of the map
let PAST = [], NEXT = [];               // for undo and redo: maps as JSON
let BASE = null;                        // the map as the server had it when the editing began, as JSON

const ICONS = {
  phone: '<path fill-rule="evenodd" d="M2 10C1 3.5 23 3.5 22 10v1.5h-5V9H7v2.5H2zM8 11h8l4 9H4zm4 2a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z"/>',
  modem: '<path fill-rule="evenodd" d="M1.5 13h21v8h-21zM4 16v2h2v-2zm4 0v2h2v-2zm4 0v2h2v-2zm6 0v2h2v-2z"/><path d="M3 7.5q3-7 6 0t6 0t6 0" fill="none" stroke="currentColor" stroke-width="2.2"/>',
};

async function api(path, body) {
  const file = body instanceof FormData;
  const r = await fetch(path, body === undefined ? {} : { method: "POST", body: file ? body : JSON.stringify(body),
    headers: file ? {} : { "Content-Type": "application/json" } });
  const d = await r.json().catch(() => ({}));
  if (r.status === 401 && d.login) { location.href = "/login.html?next=/map"; throw new Error("sign in first"); }
  if (!r.ok) throw Object.assign(new Error(d.error || r.statusText), { status: r.status });
  return d;
}
let toastTimer = 0;
function toast(msg, bad) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "show" + (bad ? " err" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.className = ""), 4500);
}

// ---------- numbers ----------
const podOf = (t) => MAP.pods.find((p) => p.id === t.pod);
function autoNumber(t) {
  const pre = podOf(t)?.prefix;
  return pre && /^\d+$/.test(t.label) ? pre + t.label.replace(/^0+(?=\d)/, "").padStart(2, "0") : "";
}
const numberOf = (t) => t.number ?? (t.fed ? "" : autoNumber(t));     // fed: its phone hangs on something else, no NID
const feet = (inches) => {
  const n = Math.round(inches);
  return `${Math.floor(n / 12)}'${n % 12 ? `-${n % 12}"` : ""}`;
};

// ---------- drawing ----------
const BUSY = ["ringing", "connected", "offhook", "failed"];
const linesOf = (t) => [...new Set([numberOf(t), ...(t.lines || [])])].filter(Boolean);
function tableState(t) {
  const n = numberOf(t);
  let x = n && LIVE?.numbers[n];
  if (t.lines) {                          // a phone with several lines shows the busiest
    const rank = (y) => (y && !y.stale && BUSY.includes(y.state) ? BUSY.indexOf(y.state) : 9);
    const best = linesOf(t).map((l) => LIVE?.numbers[l]).filter(Boolean).sort((a, b) => rank(a) - rank(b))[0];
    if (rank(best) < 9 || !n) x = best;
    if (rank(best) === 9 && !n) return { n, cls: ["fed", best?.line?.device && "plugged", (!best || best.stale || best.state === "wait") && "stale"].filter(Boolean).join(" "), st: t.fed, x: best };
  } else if (!n && t.fed) return { n, cls: "fed", st: t.fed };
  if ((!n && !x) || !LIVE) return { n, cls: "wait", st: "" };
  if (!x) return { n, cls: "none", st: "no line" };
  const cls = x.line?.device ? ["plugged", x.state] : [x.state];     // as on the dashboard
  if (x.stale) cls.push("stale");
  const st = x.state === "connected" ? `${x.direction === "outbound" ? "▶" : "◀"} ${x.peer || "?"}`
    : { offhook: "OFF HOOK", ringing: "RINGING", failed: "FAILED", unregistered: "offline" }[x.state] || "";
  return { n, cls: cls.join(" "), st, x };
}
// with the wiring on, a table says which line of which block it gets
function wiredState(t) {
  const w = WIRED.tables[t.id], n = numberOf(t);
  if (!w && t.fed) return { n, cls: "fed", st: t.fed };
  return { n, cls: w?.port ? "wired" : "none", st: w?.port ? `${nodeOf(w.block).name}-${w.line}` : "" };
}
function tableSvg(t) {
  const s = WIRES ? wiredState(t) : tableState(t), tall = t.h > t.w, cx = t.x + t.w / 2, cy = t.y + t.h / 2;
  const short = Math.min(t.w, t.h), long = Math.max(t.w, t.h);
  const icon = s.x?.line?.device && ICONS[s.x.line.device];
  // the number as big as the table allows: a mono digit is 0.6 em wide
  const room = tall ? t.w - 1 : t.w - 34, big = Math.min(short * .5, room / (.6 * Math.max(4, s.n.length || 4)));
  const words = tall ? s.st.replace("OFF HOOK", "OFF").replace("RINGING", "RING").replace("no line", "") : s.st;
  const small = Math.min(short * .27, (tall ? t.w - 3 : t.w - 20) / (.6 * Math.max(5, words.length)));
  const text = (cls, x, y, size, what) => what ? `<text class="${cls}" x="${x}" y="${y}" font-size="${size.toFixed(1)}">${esc(what)}</text>` : "";
  const twice = EDIT && s.n && TWICE.has(s.n);
  return `<g class="tb ${s.cls}${SEL.has("t:" + t.id) ? " sel" : ""}${twice ? " twice" : ""}" data-k="t:${esc(t.id)}">
    <rect x="${t.x}" y="${t.y}" width="${t.w}" height="${t.h}" rx="3"/>` +
    (tall
      ? text("lb", cx, t.y + 9, 9, s.n ? t.label : "") + text("nr", cx, cy, s.n ? big : 14, s.n || t.label)
        + text("st", cx, cy + big + 3, small, words)
      : text("lb", t.x + 10, t.y + 8, 9, s.n ? t.label : "") + text("nr", cx, words ? cy - short * .13 : cy, s.n ? big : 14, s.n || t.label)
        + text("st", cx, t.y + t.h - short * .2, small, words)) +
    (icon ? `<svg class="ico" viewBox="0 0 24 24" ${tall
      ? `x="${cx - 6}" y="${t.y + long - 17}"` : `x="${t.x + t.w - 16}" y="${t.y + 3}"`} width="12" height="12">${icon}</svg>` : "") + "</g>";
}
const nodeOf = (id) => MAP.nodes.find((n) => n.id === id);
const nodeMap = () => new Map(MAP.nodes.map((n) => [n.id, n]));
const line = (cls, pts, more = "") => `<polyline class="${cls}" points="${pts.map((p) => p.join(",")).join(" ")}" ${more}/>`;
// where a phone's line meets its table: where somebody put it, else the spot nearest to the NID
function cordEnd(n, j, t) {
  const cx = t.x + t.w / 2, cy = t.y + t.h / 2, near = (v, mid, size, edge) => Math.min(mid + size / 2 - edge, Math.max(mid - size / 2 + edge, v));
  return j.at ? [near(cx + j.at[0], cx, t.w, 2), near(cy + j.at[1], cy, t.h, 2)] : [near(n.x, cx, t.w, 7), near(n.y, cy, t.h, 7)];
}
function drawWires() {
  const box = $("#sm-wires"), under = $("#sm-cables");     // cables run behind the tables, NIDs and blocks sit on top
  if (!WIRES) { put(under, ""); return put(box, ""); }
  const nodes = nodeMap(), sel = (k) => (SEL.has(k) ? " sel" : "");
  const cables = (list) => list.map((c) => {
    const pts = Wiring.path(c, nodes);
    return line("cable " + c.kind + sel("c:" + c.id), pts) + line("grab", pts, `data-k="c:${esc(c.id)}"`);
  }).join("");
  const top = MAP.cables.filter((c) => SEL.has("c:" + c.id)), rest = MAP.cables.filter((c) => !top.includes(c));   // a picked one comes to the front
  put(under, cables(rest.filter((c) => c.kind === "rj21")) + cables(rest.filter((c) => c.kind !== "rj21")));
  const cords = [], ends = [], byId = new Map(MAP.tables.map((t) => [t.id, t]));
  const boxes = MAP.nodes.map((n) => {
    if (n.kind === "nid") n.jacks.forEach((j) => {
      const t = byId.get(j.table);
      if (!t) return;
      const [x, y] = cordEnd(n, j, t), color = Wiring.color(n, j, WIRED.colors);
      cords.push(line("cord " + color, [[n.x, n.y], [x, y]]), `<circle class="cordend ${color}" cx="${x}" cy="${y}" r="2"/>`);
      if (EDIT) ends.push(`<circle class="cordgrip ${color}" data-k="j:${esc(n.id)}:${esc(t.id)}" cx="${x}" cy="${y}" r="5"/>`);
    });
    const [w, h, size] = { nid: [18, 14, 7], block: [30, 32, 10], rack: [44, 24, 11] }[n.kind];
    return `<g class="node ${n.kind}${sel("n:" + n.id)}" data-k="n:${esc(n.id)}"><rect x="${n.x - w / 2}" y="${n.y - h / 2}" width="${w}" height="${h}" rx="2"/>
      <text x="${n.x}" y="${n.y}" font-size="${size}">${n.kind === "nid" ? "NID" : esc(n.name)}</text>${
      n.kind === "nid" ? `<text class="tag" x="${n.x}" y="${n.y + 12}" font-size="6">${esc(n.name)}</text>` : ""}</g>`;
  });
  const c = EDIT && picked("c").length === 1 && MAP.cables.find((x) => x.id === picked("c")[0]);
  const grips = c ? c.via.map((p, i) => `<circle class="grip" data-k="h:${esc(c.id)}:${i}" cx="${p[0]}" cy="${p[1]}" r="5"/>`) : [];
  put(box, cables(top) + cords.join("") + boxes.join("") + ends.join("") + grips.join(""));
}
let DRAWN = {}, TWICE = new Set();
const put = (parent, html) => { parent.innerHTML = html; };
function drawTables() {                  // only what changed, so the pulse of a ringing table goes on
  const box = $("#sm-tables"), seen = {};
  if (EDIT) {
    const count = {};
    MAP.tables.forEach((t) => { const n = numberOf(t); if (n) count[n] = (count[n] || 0) + 1; });
    TWICE = new Set(Object.keys(count).filter((n) => count[n] > 1));
  }
  for (const t of MAP.tables) {
    const html = tableSvg(t), old = DRAWN[t.id];
    seen[t.id] = { html, el: old?.el };
    if (old?.html === html) continue;
    const tmp = document.createElementNS("http://www.w3.org/2000/svg", "g");
    put(tmp, html);
    seen[t.id].el = tmp.firstElementChild;
    if (old) old.el.replaceWith(seen[t.id].el); else box.appendChild(seen[t.id].el);
  }
  for (const id in DRAWN) if (!seen[id]) DRAWN[id].el.remove();
  DRAWN = seen;
}
function draw() {
  $("#sm-empty").hidden = !!MAP;
  document.body.classList.toggle("editing", EDIT);
  document.body.classList.toggle("wires", WIRES);
  WIRED = MAP && Wiring.trace(MAP, (t) => numberOf(t) || t.label || "?");
  if (!MAP) {
    ["#sm-walls", "#sm-cables", "#sm-tables", "#sm-wires", "#sm-names", "#sm-over"].forEach((s) => put($(s), ""));
    DRAWN = {};
    $("#sm-empty").textContent = "No show map yet. Press Edit, then Import DXF or start drawing.";
    return;
  }
  const sel = (k) => (SEL.has(k) ? " sel" : "");
  put($("#sm-walls"), MAP.walls.map((w, i) =>
    `<polyline class="wall${sel("w:" + i)}" data-k="w:${i}" points="${w.map((p) => p.join(",")).join(" ")}"/>`).join(""));
  drawTables();
  drawWires();
  put($("#sm-names"), MAP.pods.map((p) =>
    `<text class="pod${sel("p:" + p.id)}" data-k="p:${esc(p.id)}" x="${p.x}" y="${p.y}" font-size="24">${esc(p.name || "?")}${
      EDIT ? `<tspan class="pre" x="${p.x}" dy="22" font-size="13">${esc(p.prefix ? p.prefix + "xx" : "no digits")}</tspan>` : ""}</text>`).join("") +
    MAP.texts.map((t, i) =>
      `<text class="note${sel("x:" + i)}" data-k="x:${i}" x="${t.x}" y="${t.y}" font-size="${t.size}">${esc(t.text)}</text>`).join(""));
  status();
}
// is the number on the router port the drawing gives it? true, false, or null: not known
function onPlan(t) {
  const w = WIRED.tables[t.id], x = LIVE?.numbers[numberOf(t)];
  return !w?.port || !LIVE ? null : !!x && x.router === w.router && (!x.where || x.where === w.port);
}
function status() {
  const once = new Set(), fresh = (l) => !once.has(l) && once.add(l);     // three phones on the same line are one call
  const all = MAP ? MAP.tables.flatMap((t) => (t.lines ? linesOf(t).filter(fresh).map((l) => ({ x: LIVE?.numbers[l], cls: "" })) : [tableState(t)])) : [], n = (f) => all.filter(f).length;
  const is = (s) => (x) => x.x?.state === s;
  const tables = n(is("connected")), many = (k, one, more = one + "s") => `${k} ${k === 1 ? one : more}`;
  if (WIRES && MAP) {
    const kinds = (k) => MAP.nodes.filter((x) => x.kind === k).length, cat5 = MAP.cables.filter((c) => c.kind !== "rj21").length;
    const right = MAP.tables.filter((t) => onPlan(t) === true).length, all = Object.values(WIRED.tables).filter((x) => x.port).length;
    $("#sm-counts").textContent = MAP.nodes.length ? [many(kinds("block"), "block"), many(kinds("nid"), "NID"), many(cat5, "red or blue cable", "red and blue cables"),
      all && LIVE && `${right} of ${all} lines set up on the routers as drawn`].filter(Boolean).join(" · ") : "No wiring drawn yet: Edit has the tools";
  } else $("#sm-counts").textContent = !MAP || !LIVE ? "" : [
    many(tables, "table") + " in a call", n(is("ringing")) && `${n(is("ringing"))} ringing`,
    n(is("offhook")) && `${n(is("offhook"))} off hook`, n(is("failed")) && many(n(is("failed")), "failed call"),
    many(n((x) => x.x?.line?.device), "phone") + " found",
    n((x) => x.cls === "none") && many(n((x) => x.cls === "none"), "table") + " without a line"].filter(Boolean).join(" · ");
  $("#sm-bad").textContent = OLD ? `This page has been updated: ${DIRTY ? "save, then " : ""}reload it` : WIRES && WIRED?.problems.length ? `${many(WIRED.problems.length, "problem")}: ${WIRED.problems[0]}` : LIVE?.lost || (LIVE?.routers || []).filter((r) => r.error).map((r) => `${r.name} isn't answering`).join(" · ");
  const bar = $("#sm-status").offsetHeight;
  if (bar !== BAR) { BAR = bar; if (FITTED && !DRAG) fit(); }
}

// ---------- the view ----------
function bounds() {
  const xs = [], ys = [];
  MAP?.tables.forEach((t) => { xs.push(t.x, t.x + t.w); ys.push(t.y, t.y + t.h); });
  MAP?.walls.forEach((w) => w.forEach(([x, y]) => { xs.push(x); ys.push(y); }));
  MAP?.texts.forEach((t) => { xs.push(t.x); ys.push(t.y); });
  MAP?.pods.forEach((p) => { xs.push(p.x); ys.push(p.y); });
  if (WIRES) MAP?.nodes.forEach((n) => { xs.push(n.x); ys.push(n.y); });
  if (!xs.length) return { x: 0, y: 0, w: 1200, h: 720 };
  const x = Math.min(...xs), y = Math.min(...ys);
  return { x, y, w: Math.max(...xs) - x || 100, h: Math.max(...ys) - y || 100 };
}
function setView(v) {
  VIEW = v;
  svg.setAttribute("viewBox", `${v.x} ${v.y} ${v.w} ${v.h}`);
}
let FITTED = true, BAR = 30;             // BAR: how high the line at the bottom is
function fit() {                         // the plan as big as it goes, clear of the bars
  const b = bounds(), W = innerWidth, H = innerHeight;
  const side = EDIT ? [140, 275] : [16, 16], tops = [EDIT || !document.body.classList.contains("quiet") ? 62 : 14, BAR + 14];
  const k = Math.max(b.w / (W - side[0] - side[1]), b.h / (H - tops[0] - tops[1]));
  const left = side[0] + (W - side[0] - side[1] - b.w / k) / 2, top = tops[0] + (H - tops[0] - tops[1] - b.h / k) / 2;
  setView({ x: b.x - left * k, y: b.y - top * k, w: W * k, h: H * k });
  FITTED = true;
}
const scale = () => VIEW.w / innerWidth;                       // inches per pixel
const at = (e) => [VIEW.x + e.clientX * scale(), VIEW.y + e.clientY * scale()];
svg.addEventListener("wheel", (e) => {
  e.preventDefault();
  const [x, y] = at(e), k = Math.min(20, Math.max(.05, Math.exp(e.deltaY * .0012)));
  if ((VIEW.w * k > 30000 && k > 1) || (VIEW.w * k < 60 && k < 1)) return;
  FITTED = false;
  setView({ x: x - (x - VIEW.x) * k, y: y - (y - VIEW.y) * k, w: VIEW.w * k, h: VIEW.h * k });
}, { passive: false });
addEventListener("resize", () => {
  if (FITTED) return fit();
  setView({ ...VIEW, w: innerWidth * (VIEW.w / svg.dataset.w || 1), h: innerHeight * (VIEW.w / svg.dataset.w || 1) });
});
const noteSize = () => { svg.dataset.w = innerWidth; };
addEventListener("resize", noteSize);
noteSize();

// ---------- live ----------
async function live() {
  if (!MAP?.id || document.hidden) return;
  const id = MAP.id;
  try {
    const d = await api("/api/showmap/live?id=" + encodeURIComponent(id));
    if (MAP?.id !== id) return;
    LIVE = d;
    OLD = d.code !== (CODE ??= d.code);
    if (OLD && !EDIT && !DIRTY && !DRAG && !document.fullscreenElement) {
      if (WIRES) localStorage.setItem("retro_wiring", "1");
      return location.reload();
    }
  } catch (e) { LIVE = { ...(LIVE || { numbers: {}, routers: [] }), lost: "No connection to Retro SD-WAN: " + e.message }; }
  if (!DRAG) drawTables();
  status();
  if (INFO) showInfo(INFO);
}
let liveBusy = false;
async function liveTick() {
  if (liveBusy) return;
  liveBusy = true;
  try { await live(); } finally { liveBusy = false; }
}

// a click on a table tells all about its line; with the wiring on, NIDs, blocks and cables too
let INFO = null;
const row = (a, b) => (b ? `<tr><td>${a}</td><td>${esc(b)}</td></tr>` : "");
const lineName = (w) => (w?.port ? `${nodeOf(w.block).name} line ${w.line} (${w.router} ${w.port})` : "");
function tableCard(id) {
  const t = MAP.tables.find((x) => x.id === id);
  if (!t) return "";
  const s = tableState(t), { n, st } = s, x = t.lines && !n ? null : s.x, when = (s) => new Date(s * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const l = x?.line, w = WIRED.tables[id];
  const words = { idle: "on hook", offhook: "off the hook", ringing: "ringing", connected: `in a call ${st}`, failed: "the call failed",
    registered: "idle", unregistered: "offline", wait: "asking the router…" };
  const says = (y) => (y.state === "connected" ? `in a call ${y.direction === "outbound" ? "▶" : "◀"} ${y.peer || "?"}` : words[y.state] || y.state);
  return `<h3>${esc([podOf(t)?.name, t.label && "table " + t.label].filter(Boolean).join(" "))}</h3><table>
    ${row("Number", n || (t.fed ? "" : "none"))}${row("Fed by", t.fed)}${(t.lines || []).map((l) => { const y = LIVE?.numbers[l]; return row("Line " + l, y ? `${says(y)}, ${y.router} ${y.where || ""}` : "no router has this number"); }).join("")}${t.lines && !n ? "" : row("Now", x ? words[x.state] || x.state : n ? "no router has this number" : "")}
    ${row("Phone", l?.device ? `${l.device}, ${l.how === "registered" ? "registered" : (l.how === "heard" ? "found " : "last used ") + when(l.at)}`
      : l ? "nothing found " + when(l.tested) : x?.kind === "analog" ? "not checked yet" : "")}
    ${row("Line", x ? `${x.router} ${x.where || ""}` : "")}${row("Router says", x?.label)}
    ${WIRES && w ? row("Drawn", lineName(w)) + row("NID", `${nodeOf(w.nid).name}, ${w.color} trunk${nodeOf(w.nid).bond ? " (bonded)" : ""}, jumpers on ${w.pos}`) : ""}
    ${WIRES && onPlan(t) === false ? row("To do", x ? "the router has it on another port" : "set it up on the router") : ""}
    ${row("Table", `${feet(Math.max(t.w, t.h))} × ${feet(Math.min(t.w, t.h))}`)}</table>`;
}
function nodeCard(id) {
  const n = nodeOf(id), num = (tid) => { const t = MAP.tables.find((x) => x.id === tid); return t ? numberOf(t) || t.label : "?"; };
  if (!n) return "";
  if (n.kind === "nid") {
    const tr = WIRED.trunks[id], feed = (k) => (tr[k] ? `${tr[k].block.name} lines ${tr[k].first}-${tr[k].first + 3}` : "");
    return `<h3>NID ${esc(n.name)}</h3><table>${n.bond ? row("Cable", feed("red") || "none") + row("Bond", "all 8 jumpers on BOND TRUNKS")
      : row("Red, trunk 1", feed("red")) + row("Blue, trunk 2", feed("blue"))}${["red", "blue"].map((k) => row(`${k} on to`, plugs(id, k).to.map((c) => nodeOf(c.b).name).join(", "))).join("")}${row("Note", n.note)}</table><table><tr><td>Phone</td><td>Jack</td><td>Jumpers</td><td>Line</td></tr>${n.jacks.map((j) =>
      `<tr><td><b>${esc(num(j.table))}</b></td><td>${n.bond ? "any" : j.on}</td><td>${j.pos}</td><td>${esc(lineName(WIRED.tables[j.table]))}</td></tr>`).join("")}</table>`;
  }
  const out = MAP.cables.filter((c) => c.a === id && c.kind !== "rj21").sort((a, b) => a.first - b.first);
  let at = 1;
  return `<h3>${esc(n.name || n.kind)}</h3><table>${n.feeds.map((f) => { const from = at; at += f.count;
    return row(`Lines ${from}-${at - 1}`, `${f.router} ${f.port} to ${Wiring.portAt(f.port, f.count - 1)}`); }).join("")}
    ${out.map((c) => row(c.first ? `${c.first}-${c.first + 3} ${c.kind}` : c.kind, `to NID ${nodeOf(c.b)?.name}`)).join("")}</table>`;
}
const spanOf = (f) => `${f.block.name} ${f.first}-${f.first + 3}`;
function lengthOf(c) {
  const nodes = nodeMap(), drawn = feet(Wiring.length(Wiring.path(c, nodes))) + " drawn", size = Wiring.size(c, nodes, MAP.stock);
  return c.kind === "rj21" || !MAP.stock?.length ? drawn : `${size ? `${size}' cable` : "no cable is long enough"}, ${drawn}`;
}
// where a NID's cables come from and go to
const plugs = (id, k) => ({ from: MAP.cables.find((c) => c.b === id && c.kind === k), to: MAP.cables.filter((c) => c.a === id && c.kind === k) });
function cableCard(id) {
  const c = MAP.cables.find((x) => x.id === id);
  if (!c) return "";
  return `<h3>${c.kind === "rj21" ? "RJ21 cable" : c.kind + " cable"}</h3><table>${row("From", nodeOf(c.a)?.name)}${row("To", nodeOf(c.b)?.name)}
    ${row("Lines", WIRED.runs[id] ? spanOf(WIRED.runs[id]) : "")}${row("Length", lengthOf(c))}</table>`;
}
function showInfo(key, e) {
  const box = $("#sm-info"), html = MAP && key ? ({ t: tableCard, n: nodeCard, c: cableCard }[key[0]]?.(key.slice(2)) || "") : "";
  INFO = html ? key : null;
  box.hidden = !html;
  if (!html) return;
  box.innerHTML = html;
  if (e) {
    box.style.left = Math.min(e.clientX + 14, innerWidth - box.offsetWidth - 10) + "px";
    box.style.top = Math.min(e.clientY + 14, innerHeight - box.offsetHeight - 10) + "px";
  }
}

// ---------- the chart: how to label, jumper and connect everything, to print ----------
const circuit = (w, number) => (w?.block ? `${nodeOf(w.block).name}P${w.line}J${w.pos}-${number}` : "?");
function chart() {
  const nodes = nodeMap(), byId = new Map(MAP.tables.map((t) => [t.id, t])), num = (id) => numberOf(byId.get(id)) || byId.get(id).label;
  const order = new Map();                // NIDs as they hang on the blocks
  Object.entries(WIRED.trunks).forEach(([id, tr]) => { const f = tr.red || tr.blue, b = f ? MAP.nodes.indexOf(f.block) : 999; order.set(id, b * 1000 + (f?.first || 0) * 10 + (WIRED.runs[plugs(id, "red").from?.id || plugs(id, "blue").from?.id]?.leg || 0)); });
  const nids = MAP.nodes.filter((n) => n.kind === "nid").sort((a, b) => order.get(a.id) - order.get(b.id));
  const cat5 = MAP.cables.filter((c) => WIRED.runs[c.id]).sort((a, b) => { const [p, q] = [WIRED.runs[a.id], WIRED.runs[b.id]];
    return MAP.nodes.indexOf(p.block) - MAP.nodes.indexOf(q.block) || p.first - q.first || p.leg - q.leg; });
  const count = {};
  cat5.forEach((c) => { const k = `${c.kind} ${Wiring.size(c, nodes, MAP.stock) || "?"}'`; count[k] = (count[k] || 0) + 1; });
  const jacks = (n, k) => { const js = n.jacks.filter((j) => j.on === k), c = Wiring.color(n, { on: k }, WIRED.colors); return [0, 1].map((i) => js[i]
    ? `<td class="${c}">${esc(js[i].pos)}</td><td class="${c}"><b>${esc(num(js[i].table))}</b></td><td class="${c} id">${esc(circuit(WIRED.tables[js[i].table], num(js[i].table)))}</td>` : `<td class="${c}"></td>`.repeat(3)).join(""); };
  const way = (n, k) => { const { from, to } = plugs(n.id, k), r = from && WIRED.runs[from.id];
    return from ? `<span class="${k}">${k}</span> ${esc(r ? spanOf(r) : "?")}${nodeOf(from.a).kind === "nid" ? " from " + esc(nodeOf(from.a).name) : ""}${to.length ? `, out to ${esc(to.map((c) => nodeOf(c.b).name).join(", "))}` : ""}` : ""; };
  const blocks = MAP.nodes.filter((n) => n.kind === "block").map((b) => {
    const total = b.feeds.reduce((s, f) => s + f.count, 0), at = {};
    Object.entries(WIRED.tables).forEach(([t, w]) => { if (w.block === b.id) at[w.line] = [num(t), nodeOf(w.nid).name]; });
    return `<table class="blk"><caption>Block ${esc(b.name)}</caption><tr><th>Line</th><th>Router port</th><th>Number</th><th>NID</th></tr>${Array.from({ length: total }, (_, i) => {
      const p = Wiring.feedOf(b, i + 1);
      return `<tr class="${i % 4 === 3 ? "end" : ""}"><td>${i + 1}</td><td>${esc(`${p.router} ${p.port}`)}</td><td><b>${esc(at[i + 1]?.[0] || "")}</b></td><td>${esc(at[i + 1]?.[1] || "")}</td></tr>`; }).join("")}</table>`;
  }).join("");
  put($("#sm-chart"), `<div class="bar"><button data-act="print" class="accent">Print</button> <button data-act="closechart">Back to the map</button></div>
    <h1>${esc(MAP.name)}: wiring</h1>
    ${WIRED.problems.length ? `<p class="stop"><b>Not buildable yet:</b> ${WIRED.problems.map(esc).join("; ")}</p>` : ""}
    <p><b>To bring:</b> ${[`${nids.length} NIDs`, ...Object.keys(count).sort().map((k) => `${count[k]} × ${k}`)].map(esc).join(", ")}</p>
    ${MAP.tables.some((t) => t.fed && !WIRED.tables[t.id]) ? `<p><b>Not on a NID:</b> ${MAP.tables.filter((t) => t.fed && !WIRED.tables[t.id]).map((t) => esc(`${podOf(t)?.name || ""} table ${t.label} (${t.fed})`)).join(", ")}</p>` : ""}
    <h2>NIDs</h2><p>Red is trunk 1, blue is trunk 2. For each phone jack put two jumpers over the number under <i>J</i>, one for ring and one for tip.
    ${nids.some((n) => n.bond) ? "Only NIDs that say so get the BOND TRUNKS jumpers." : "No jumpers on BOND TRUNKS, on any NID."} The label is block, P line, J jumper, number.</p>
    <table class="nids"><tr><th rowspan="2">NID</th><th colspan="6" class="red">Red jacks</th><th colspan="6" class="blue">Blue jacks</th><th rowspan="2">Cables</th>${nids.some((n) => n.note) ? '<th rowspan="2">Note</th>' : ""}</tr>
    <tr>${"<th>J</th><th>Phone</th><th>Label</th>".repeat(4)}</tr>${nids.map((n) => `<tr><td><b>${esc(n.name)}</b>${n.bond ? " BOND" : ""}</td>${jacks(n, "red")}${jacks(n, "blue")}
      <td class="way">${["red", "blue"].map((k) => way(n, k)).filter(Boolean).join("<br>")}</td>${nids.some((x) => x.note) ? `<td class="way note">${esc(n.note || "")}</td>` : ""}</tr>`).join("")}</table>
    <h2>Red and blue cables</h2><p>The drawn way plus ${Wiring.SPARE} feet has to fit the cable. Label both ends.</p>
    <table class="cbl"><tr><th>Label</th><th>Cable</th><th>From</th><th>To</th><th>Drawn</th></tr>${cat5.map((c) => `<tr><td><b>${esc(spanOf(WIRED.runs[c.id]))}${WIRED.runs[c.id].leg > 1 ? " part " + WIRED.runs[c.id].leg : ""}</b></td>
      <td class="${c.kind}">${c.kind} ${Wiring.size(c, nodes, MAP.stock) || "?"}'</td><td>${esc(nodeOf(c.a).name)}</td><td>${esc(nodeOf(c.b).name)}</td><td>${feet(Wiring.length(Wiring.path(c, nodes)))}</td></tr>`).join("")}</table>
    <h2>Blocks</h2><div class="blks">${blocks}</div>`);
  $("#sm-chart").hidden = false;
}

// ---------- editing: what is picked, undo ----------
const uid = () => "n" + Math.random().toString(36).slice(2, 10);
const snapshot = () => JSON.stringify(MAP);
function changed(before) {               // call after a change, with the map as it was
  if (before === snapshot()) return;
  PAST.push(before);
  if (PAST.length > 200) PAST.shift();
  NEXT = [];
  setDirty(true);
}
function change(f) {
  const before = snapshot();
  f();
  changed(before);
  draw();
  props();
}
function setDirty(d) { DIRTY = d; $("#sm-dirty").hidden = !d; }
function step(from, to) {
  if (!from.length) return;
  to.push(snapshot());
  const { id, rev } = MAP;
  MAP = { ...JSON.parse(from.pop()), id, rev };
  SEL.clear();
  setDirty(true);
  draw();
  props();
}
const picked = (kind) => [...SEL].filter((k) => k[0] === kind).map((k) => k.slice(2));
const pickedTables = () => { const ids = new Set(picked("t")); return MAP.tables.filter((t) => ids.has(t.id)); };
function pick(keys, add) {
  if (!add) SEL.clear();
  keys.forEach((k) => (add && SEL.has(k) ? SEL.delete(k) : SEL.add(k)));
  draw();
  props();
}
function wholePod(id) {
  const ids = new Set(MAP.tables.filter((t) => t.pod === id).map((t) => t.id));
  return ["p:" + id, ...[...ids].map((t) => "t:" + t), ...(WIRES ? MAP.nodes.filter((n) => n.jacks.some((j) => ids.has(j.table))).map((n) => "n:" + n.id) : [])];
}
function movePicked(from, dx, dy) {      // from: the map before the move
  const r = (v) => Math.round(v * 100) / 100;
  MAP.tables.forEach((t, i) => { if (SEL.has("t:" + t.id)) { t.x = r(from.tables[i].x + dx); t.y = r(from.tables[i].y + dy); } });
  MAP.pods.forEach((p, i) => { if (SEL.has("p:" + p.id)) { p.x = r(from.pods[i].x + dx); p.y = r(from.pods[i].y + dy); } });
  MAP.texts.forEach((t, i) => { if (SEL.has("x:" + i)) { t.x = r(from.texts[i].x + dx); t.y = r(from.texts[i].y + dy); } });
  MAP.nodes.forEach((n, i) => { if (SEL.has("n:" + n.id)) { n.x = r(from.nodes[i].x + dx); n.y = r(from.nodes[i].y + dy); } });
  MAP.walls.forEach((w, i) => { if (SEL.has("w:" + i)) MAP.walls[i] = from.walls[i].map(([x, y]) => [r(x + dx), r(y + dy)]); });
}
function boxOf(tables) {
  const x = Math.min(...tables.map((t) => t.x)), y = Math.min(...tables.map((t) => t.y));
  return { x, y, r: Math.max(...tables.map((t) => t.x + t.w)), b: Math.max(...tables.map((t) => t.y + t.h)) };
}
// edges of the other tables pull; else whole inches
function snap(box, dx, dy, others) {
  const near = 9 * scale(), guides = [];
  const one = (mine, theirs, d) => {
    let best = null;
    for (const m of mine) for (const o of theirs) {
      const off = o - (m + d);
      if (Math.abs(off) < near && (!best || Math.abs(off) < Math.abs(best.off))) best = { off, o };
    }
    return best;
  };
  const x = one([box.x, box.r], others.flatMap((t) => [t.x, t.x + t.w]), dx), y = one([box.y, box.b], others.flatMap((t) => [t.y, t.y + t.h]), dy);
  if (x) guides.push(`<line class="guide" x1="${x.o}" x2="${x.o}" y1="-9999" y2="19999"/>`);
  if (y) guides.push(`<line class="guide" y1="${y.o}" y2="${y.o}" x1="-9999" x2="19999"/>`);
  return { dx: x ? dx + x.off : Math.round(dx), dy: y ? dy + y.off : Math.round(dy), guides: guides.join("") };
}

// ---------- editing: the panel on the right ----------
function props() {
  const box = $("#sm-props");
  if (!EDIT || !MAP) return;
  const tables = pickedTables(), pods = picked("p"), texts = picked("x"), walls = picked("w");
  const same = (f) => (new Set(tables.map(f)).size === 1 ? f(tables[0]) : "");
  const podSelect = (v) => `<select data-f="pod"><option value="">none</option>${v === undefined ? '<option value="?" selected>(different)</option>' : ""}${
    MAP.pods.map((p) => `<option value="${esc(p.id)}" ${p.id === v ? "selected" : ""}>${esc(p.name)}</option>`).join("")}<option value="+">new pod…</option></select>`;
  const pod = pods.length === 1 && MAP.pods.find((p) => p.id === pods[0]);
  let h = "";
  if (pod) h += `<h3>Pod</h3><label>Name <input data-f="podname" value="${esc(pod.name)}"></label>
    <label>First digits <input data-f="prefix" value="${esc(pod.prefix)}" inputmode="numeric"></label>
    <p class="hint">Table 7 is ${esc(pod.prefix ? pod.prefix + "07" : "without a number")}. A new name looks the digits up: from the routers, else the first two letters on a phone's keypad.</p>
    <button class="small" data-act="order">Number the tables 1, 2, 3… clockwise</button>`;
  if (tables.length === 1) {
    const t = tables[0];
    h += `<h3>Table</h3><label>Table number <input data-f="label" value="${esc(t.label)}"></label><label>Pod ${podSelect(t.pod || "")}</label>
      <label>Phone number <input data-f="number" value="${esc(t.number ?? "")}" placeholder="${esc(autoNumber(t) || "none")}"></label>
      <p class="hint">${t.number === "" ? "This table has no phone." : "Empty: worked out from the pod."}
        <a href="#" data-act="${t.number === "" ? "auto" : "nophone"}">${t.number === "" ? "Give it one" : "No phone here"}</a></p>
      ${fedInput(t.fed, t.lines)}
      <label>Length (in) <input data-f="long" type="number" min="6" value="${Math.max(t.w, t.h)}"></label>
      <label>Depth (in) <input data-f="short" type="number" min="6" value="${Math.min(t.w, t.h)}"></label>`;
  } else if (tables.length > 1) {
    const b = boxOf(tables);
    h += `<h3>${tables.length} tables</h3>${pod ? "" : `<label>Pod ${podSelect(same((t) => t.pod || "") || (tables.some((t) => t.pod) ? undefined : ""))}</label>`}
      ${fedInput(same((t) => t.fed || ""), same((t) => (t.lines || []).join(" ")).split(" "))}
      <p class="hint">${feet(b.r - b.x)} wide, ${feet(b.b - b.y)} deep</p>`;
  }
  if (texts.length === 1) {
    const t = MAP.texts[texts[0]];
    h += `<h3>Text</h3><label>Words <input data-f="text" value="${esc(t.text)}"></label><label>Height (in) <input data-f="size" type="number" min="1" value="${t.size}"></label>`;
  }
  if (walls.length) h += `<h3>${walls.length === 1 ? "Wall" : walls.length + " walls"}</h3><p class="hint">${feet(walls.reduce((a, i) =>
    a + MAP.walls[i].slice(1).reduce((s, p, n) => s + Math.hypot(p[0] - MAP.walls[i][n][0], p[1] - MAP.walls[i][n][1]), 0), 0))} long</p>`;
  const nodes = picked("n"), cables = picked("c");
  if (nodes.length === 1 && !tables.length) h += nodeProps(nodeOf(nodes[0]));
  if (cables.length === 1 && !nodes.length) h += cableProps(MAP.cables.find((c) => c.id === cables[0]));
  if (WIRES && !h && WIRED.problems.length) h = `<h3>The wiring can't be built like this</h3>${WIRED.problems.map((x) => `<p class="hint bad">${esc(x)}</p>`).join("")}`;
  if (!h) h = `<h3>Map</h3><label>Name <input data-f="mapname" value="${esc(MAP.name)}"></label>
    <p class="hint">${MAP.tables.length} tables, ${MAP.pods.length} pods.</p>
    ${WIRES ? `<label>Cables (ft) <input data-f="stock" value="${esc(MAP.stock.join(" "))}" placeholder="any length"></label><p class="hint">The lengths of red and blue cable you have, for example 25 50.</p>` : ""}
    <p class="hint">Click something to change it. Double-click a table for its whole pod. Wheel zooms, middle button or Space moves the view.</p>`;
  if (TWICE.size) h += `<p class="bad">More than one table has: ${esc([...TWICE].join(", "))}</p>`;
  box.innerHTML = h;
}
const fedInput = (v, lines) => `<label title="For a phone that isn't on a NID, for example Merlin. The table then has no number of its own unless you type one.">Fed by <input data-f="fed" value="${esc(v || "")}" placeholder="a NID" maxlength="20"></label>${v ? `<label title="The numbers of the lines on this phone. A call on any of them lights the table.">Its lines <input data-f="lines" value="${esc((lines || []).join(" "))}" placeholder="1001 1002"></label>` : ""}`;
function nodeProps(n) {
  const name = `<label>Name <input data-f="nodename" value="${esc(n.name)}"></label>`;
  if (n.kind === "rack") return `<h3>Rack</h3>${name}`;
  if (n.kind === "block") return `<h3>Block</h3>${name}
    <label class="tall">Its lines, one router per row: name, first port, how many <textarea data-f="feeds" rows="3">${
      esc(n.feeds.map((f) => `${f.router} ${f.port} ${f.count}`).join("\n"))}</textarea></label><p class="hint">For example VOICE-1 2/0 16</p>`;
  const tables = [...MAP.tables].sort((a, b) => numberOf(a).localeCompare(numberOf(b)));
  return `<h3>NID</h3>${name}<label><span><input type="checkbox" data-f="bond" ${n.bond ? "checked" : ""}> BOND TRUNKS: one cable, four phones</span></label>
    ${[0, 1, 2, 3].map((i) => { const j = n.jacks[i]; return `<label><select data-f="jackline" data-i="${i}" ${j ? "" : "disabled"}>${
      ["red", "blue"].flatMap((k) => [1, 2, 3, 4].map((p) => `<option value="${k} ${p}" ${j?.on === k && j.pos === p ? "selected" : ""}>${k} ${p}</option>`)).join("")}</select>
      <select data-f="jacktable" data-i="${i}"><option value="">no phone</option>${tables.map((t) => `<option value="${esc(t.id)}" ${j?.table === t.id ? "selected" : ""}>${
        esc(numberOf(t) || t.label || "?")}</option>`).join("")}</select></label>`; }).join("")}
    <p class="hint">Red is trunk 1, blue trunk 2; the number is where the jumpers go. The rings on the tables can be dragged: that's where a phone's line ends. Double-click one to put it back.</p>
    <label>Note <input data-f="note" value="${esc(n.note)}"></label>`;
}
function cableProps(c) {
  const from = nodeOf(c.a), count = from.feeds.reduce((s, f) => s + f.count, 0);
  return `<h3>Cable</h3><label>Kind <select data-f="kind">${[["rj21", "RJ21"], ["red", "red"], ["blue", "blue"]].map(([k, w]) => `<option value="${k}" ${k === c.kind ? "selected" : ""}>${w}</option>`).join("")}</select></label>
    ${from.kind === "block" && c.kind !== "rj21" ? `<label>Lines <select data-f="first"><option value="">choose</option>${
      Array.from({ length: Math.ceil(count / 4) }, (_, i) => i * 4 + 1).map((f) => `<option value="${f}" ${f === c.first ? "selected" : ""}>${f}-${f + 3}</option>`).join("")}</select></label>` : ""}
    <p class="hint">${esc(from.name)} to ${esc(nodeOf(c.b).name)}, ${lengthOf(c)}. Double-click it for a new corner, double-click a corner to take it away.</p>`;
}
async function lookUp(pod) {             // the first digits for a pod's name
  const name = pod.name;
  const { prefix } = await api("/api/showmap/prefix?name=" + encodeURIComponent(name)).catch(() => ({ prefix: "" }));
  const p = MAP.pods.find((x) => x.id === pod.id);
  if (p?.name === name && prefix) change(() => (p.prefix = prefix));
}
$("#sm-props").addEventListener("change", (e) => {
  const f = e.target.dataset.f, v = e.target.value.trim(), tables = pickedTables(), t = tables[0];
  const pod = MAP.pods.find((p) => p.id === picked("p")[0]), text = MAP.texts[picked("x")[0]];
  if (["prefix", "number"].includes(f) && !/^[\d*#]*$/.test(v)) { toast("only digits, * and #", true); return props(); }
  if (["long", "short", "size"].includes(f) && !(Number(v) >= (f === "size" ? 1 : 6))) { toast("too small", true); return props(); }
  const node = nodeOf(picked("n")[0]), cable = MAP.cables.find((c) => c.id === picked("c")[0]), i = Number(e.target.dataset.i);
  let feeds;
  if (f === "feeds") {
    const rows = v.split("\n").map((x) => x.trim()).filter(Boolean).map((x) => /^(.+?)\s+(\d+(?:\/\d+)+)\s+(\d+)$/.exec(x));
    if (rows.some((x) => !x || !(x[3] >= 1 && x[3] <= 96))) { toast("each row: router, first port, how many. For example VOICE-1 2/0 16", true); return; }
    feeds = rows.map((x) => ({ router: x[1], port: x[2], count: Number(x[3]) }));
  }
  if (f === "pod" && v === "?") return;
  if (f === "pod" && v === "+") {
    const name = prompt("Name of the pod")?.trim();
    if (!name) return props();
    const b = boxOf(tables), p = { id: uid(), name: name.slice(0, 40), prefix: "", x: (b.x + b.r) / 2, y: (b.y + b.b) / 2 };
    change(() => { MAP.pods.push(p); tables.forEach((x) => (x.pod = p.id)); });
    return void lookUp(p);
  }
  change(() => {
    if (f === "podname") pod.name = v.slice(0, 40);
    else if (f === "prefix") pod.prefix = v;
    else if (f === "label") t.label = v.slice(0, 12);
    else if (f === "number") t.number = v || null;
    else if (f === "fed") tables.forEach((x) => { if (v) x.fed = v.slice(0, 20); else { delete x.fed; delete x.lines; } });
    else if (f === "lines") tables.forEach((x) => { const all = [...new Set(v.match(/[\d*#]+/g) || [])].slice(0, 12); if (all.length) x.lines = all; else delete x.lines; });
    else if (f === "pod") tables.forEach((x) => (x.pod = v || null));
    else if (f === "long" || f === "short") t[(f === "long") === (t.w >= t.h) ? "w" : "h"] = Number(v);
    else if (f === "stock") MAP.stock = [...new Set((v.match(/\d+/g) || []).map(Number).filter((x) => x > 0 && x <= 1000))].sort((a, b) => a - b);
    else if (f === "note") node.note = v.slice(0, 200);
    else if (f === "nodename") node.name = v.slice(0, 40);
    else if (f === "feeds") node.feeds = feeds;
    else if (f === "bond") node.bond = e.target.checked;
    else if (f === "jackline") { const [on, pos] = v.split(" "); Object.assign(node.jacks[i], { on, pos: Number(pos) }); }
    else if (f === "jacktable") {
      if (!v) node.jacks.splice(i, 1);
      else if (node.jacks[i]) { if (node.jacks[i].table !== v) delete node.jacks[i].at; node.jacks[i].table = v; }
      else {                              // the next free place: two on each trunk
        const n = node.jacks.length, used = (on, pos) => node.jacks.some((j) => j.on === on && j.pos === pos);
        const on = n < 2 ? "red" : "blue", pos = [1, 2, 3, 4].find((p) => !used(on, p) && !(node.bond && (used("red", p) || used("blue", p)))) || 1;
        node.jacks.push({ table: v, on, pos });
      }
    } else if (f === "kind") { cable.kind = v; if (v === "rj21") cable.first = null; }
    else if (f === "first") cable.first = Number(v) || null;
    else if (f === "text") text.text = v || text.text;
    else if (f === "size") text.size = Number(v);
    else if (f === "mapname") MAP.name = v || MAP.name;
  });
  if (f === "podname") lookUp(pod);
});

// ---------- editing: buttons and keys ----------
const TABLE = { t8: 96, t6: 72 };
const CABLES = { rj21: "rj21", red: "red", blue: "blue" }, NODES = { nid: "NID", block: "block", rack: "rack" };
let RUN = null;                          // the cable being drawn: {a, via}
let TURNED = false, WALL = null;         // the table about to be placed stands up; the wall being drawn
function setTool(t) {
  endWall();
  RUN = null;
  TOOL = t;
  $$("#sm-tools [data-tool]").forEach((b) => b.classList.toggle("on", b.dataset.tool === t));
  svg.style.cursor = t === "select" ? "" : "crosshair";
  put($("#sm-over"), "");
}
function endWall() {
  if (WALL?.length > 1) { const w = WALL; WALL = null; change(() => MAP.walls.push(w)); }
  WALL = null;
  put($("#sm-over"), "");
}
const mayDrop = () => !DIRTY || confirm("Your changes to this map aren't saved. Drop them?");
function use(map, dirty = false) {
  MAP = map && { ...map, nodes: map.nodes || [], cables: map.cables || [], stock: map.stock || [] };
  BASE = snapshot();
  LIVE = null;
  PAST = []; NEXT = []; SEL.clear(); INFO = null; DRAWN = {};
  $("#sm-info").hidden = true;
  put($("#sm-tables"), "");
  setDirty(dirty);
  picker();
  draw();
  props();
  fit();
  liveTick();
}
function picker() {
  $("#sm-pick").innerHTML = (MAP && !MAP.id ? `<option value="" selected>${esc(MAP.name)} (new)</option>` : "") +
    MAPS.map((m) => `<option value="${esc(m.id)}" ${m.id === MAP?.id ? "selected" : ""}>${esc(m.name)}</option>`).join("");
  $("#sm-pick").hidden = !MAP;
}
async function save(as) {
  if (!MAP) return;
  let name = MAP.name;
  if (as) {
    name = prompt("Save as", MAP.name + " copy")?.trim();
    if (!name) return;
  }
  let d, sent, merged = false;
  for (let tries = 1; !d; tries++) {
    const { id, rev, ...m } = MAP;
    sent = snapshot();
    try { d = await api("/api/showmap/save", { map: { ...m, name }, id: as ? null : id, rev }); } catch (e) {
      if (e.status !== 409 || tries > 3) throw e;
      const theirs = (await api("/api/showmap?id=" + encodeURIComponent(id))).map;
      if (!theirs) throw e;               // saved by somebody else meanwhile: keep their changes and mine
      MAP = mapMerge(JSON.parse(BASE), MAP, theirs);
      BASE = JSON.stringify(theirs);
      PAST = []; NEXT = []; DRAG = null;
      merged = true;
    }
  }
  BASE = JSON.stringify(d.map);
  MAPS = d.maps;
  if (snapshot() === sent) MAP = d.map;
  else Object.assign(MAP, { id: d.map.id, rev: d.map.rev });
  setDirty(MAP !== d.map);
  picker();
  draw();
  props();
  history.replaceState(null, "", "?id=" + encodeURIComponent(MAP.id));
  toast(merged ? "map saved, together with the changes somebody else made meanwhile" : "map saved");
  liveTick();
}
const ACTS = {
  turn() {
    if (TABLE[TOOL]) { TURNED = !TURNED; if (LAST) hover(LAST); return; }
    const ts = pickedTables();
    if (!ts.length) return;
    change(() => {                       // around the middle of what is picked
      const b = boxOf(ts), cx = (b.x + b.r) / 2, cy = (b.y + b.b) / 2, r = (v) => Math.round(v * 100) / 100;
      ts.forEach((t) => {
        const mx = t.x + t.w / 2 - cx, my = t.y + t.h / 2 - cy;
        [t.w, t.h] = [t.h, t.w];
        t.x = r(cx - my - t.w / 2); t.y = r(cy + mx - t.h / 2);
        MAP.nodes.forEach((n) => n.jacks.forEach((j) => { if (j.table === t.id && j.at) j.at = [-j.at[1], j.at[0]]; }));
      });
      MAP.pods.forEach((p) => { if (SEL.has("p:" + p.id)) [p.x, p.y] = [r(cx - (p.y - cy)), r(cy + (p.x - cx))]; });
    });
  },
  copy() {
    if (!SEL.size) return;
    const keys = [], off = 24;
    change(() => {
      const pods = {};
      picked("p").forEach((id) => {
        const p = MAP.pods.find((x) => x.id === id), c = { ...p, id: uid(), name: p.name + " 2", prefix: "", x: p.x + off, y: p.y + off };
        pods[id] = c.id;
        MAP.pods.push(c);
        keys.push("p:" + c.id);
      });
      pickedTables().forEach((t) => {
        const c = { ...t, id: uid(), x: t.x + off, y: t.y + off, pod: pods[t.pod] || t.pod, number: null };
        if (!pods[t.pod]) c.label = nextLabel(t.pod);
        MAP.tables.push(c);
        keys.push("t:" + c.id);
      });
      picked("x").forEach((i) => { const t = MAP.texts[i]; keys.push("x:" + (MAP.texts.push({ ...t, x: t.x + off, y: t.y + off }) - 1)); });
      picked("w").forEach((i) => keys.push("w:" + (MAP.walls.push(MAP.walls[i].map(([x, y]) => [x + off, y + off])) - 1)));
    });
    pick(keys);
  },
  del() {
    if (!SEL.size) return;
    change(() => {
      MAP.tables = MAP.tables.filter((t) => !SEL.has("t:" + t.id));
      MAP.pods = MAP.pods.filter((p) => !SEL.has("p:" + p.id));
      MAP.tables.forEach((t) => { if (t.pod && !podOf(t)) t.pod = null; });
      MAP.texts = MAP.texts.filter((_, i) => !SEL.has("x:" + i));
      MAP.walls = MAP.walls.filter((_, i) => !SEL.has("w:" + i));
      MAP.nodes = MAP.nodes.filter((n) => !SEL.has("n:" + n.id));
      MAP.cables = MAP.cables.filter((c) => !SEL.has("c:" + c.id) && nodeOf(c.a) && nodeOf(c.b));
      const left = new Set(MAP.tables.map((t) => t.id));
      MAP.nodes.forEach((n) => (n.jacks = n.jacks.filter((j) => left.has(j.table))));
      SEL.clear();
    });
  },
  undo: () => step(PAST, NEXT),
  redo: () => step(NEXT, PAST),
  order() {
    const pod = MAP.pods.find((p) => p.id === picked("p")[0]), ts = MAP.tables.filter((t) => t.pod === pod?.id);
    if (!ts.length) return toast("this pod has no tables", true);
    const b = boxOf(ts), cx = (b.x + b.r) / 2, cy = (b.y + b.b) / 2;
    // clockwise, from the table in the top left corner
    const turn = (t) => Math.atan2((t.y + t.h / 2 - cy) / (b.b - b.y), (t.x + t.w / 2 - cx) / (b.r - b.x));
    const first = ts.reduce((a, t) => (t.y + t.h / 2 - a.y - a.h / 2 < -8 || (Math.abs(t.y + t.h / 2 - a.y - a.h / 2) <= 8 && t.x < a.x) ? t : a));
    const start = turn(first), lap = (t) => (turn(t) - start + 4 * Math.PI + 1e-6) % (2 * Math.PI);
    change(() => ts.sort((p, q) => lap(p) - lap(q)).forEach((t, i) => (t.label = String(i + 1))));
  },
  nophone: () => change(() => (pickedTables()[0].number = "")),
  auto: () => change(() => (pickedTables()[0].number = null)),
  save: () => save(),
  as: () => save(true),
  new() {
    if (!mayDrop()) return;
    const name = prompt("Name of the new map", "New show")?.trim();
    if (name) use({ name, pods: [], tables: [], walls: [], texts: [] }, true);
  },
  async drop() {
    if (!MAP?.id) return mayDrop() && start();
    if (!confirm(`Delete the map "${MAP.name}" for good?`)) return;
    MAPS = (await api("/api/showmap/delete", { id: MAP.id })).maps;
    setDirty(false);
    await start();
    toast("map deleted");
  },
  import: () => $("#sm-file").click(),
  chart,
  print: () => window.print(),
  closechart: () => ($("#sm-chart").hidden = true),
};
$("#sm-file").addEventListener("change", async (e) => {
  const file = e.target.files[0], fd = new FormData();
  e.target.value = "";
  if (!file || !mayDrop()) return;
  fd.append("file", file);
  try {
    const { drawings } = await api("/api/showmap/import", fd);
    let n = 0;
    if (drawings.length > 1) {
      const a = prompt("This file has several floor plans. Which one?\n\n" +
        drawings.map((d, i) => `${i + 1}: ${d.name} (${d.tables.length} tables)`).join("\n"), "1");
      n = Number(a) - 1;
      if (!drawings[n]) return;
    }
    use(drawings[n], true);
    toast(`${drawings[n].tables.length} tables read. Look it over, then Save.`);
  } catch (err) { toast(err.message, true); }
});
const act = (name) => Promise.resolve().then(() => (MAP || ["new", "import"].includes(name)) && ACTS[name]()).catch((e) => toast(e.message, true));
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-act], [data-tool]");
  if (!b) return;
  e.preventDefault();
  if (b.dataset.tool) { if (MAP) setTool(b.dataset.tool); else toast("start with New map or Import DXF", true); } else act(b.dataset.act);
});
let SPACE = false;
addEventListener("keydown", (e) => {
  if (/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) return;
  if (!$("#sm-chart").hidden) { if (e.key === "Escape") act("closechart"); return; }
  const k = e.key.toLowerCase(), ctrl = e.ctrlKey || e.metaKey;
  if (k === "f" && !ctrl) return fullScreen();
  if (k === "w" && !ctrl && !EDIT) return setWires(!WIRES);
  if (!EDIT) return;
  const go = (f) => { e.preventDefault(); f(); };
  if (k === " ") return go(() => (SPACE = true));
  if (ctrl) {
    const a = { z: e.shiftKey ? "redo" : "undo", y: "redo", d: "copy", s: "save" }[k];
    if (a) return go(() => act(a));
    if (k === "a" && MAP) return go(() => pick([...MAP.tables.map((t) => "t:" + t.id), ...MAP.pods.map((p) => "p:" + p.id),
      ...MAP.walls.map((_, i) => "w:" + i), ...MAP.texts.map((_, i) => "x:" + i), ...MAP.nodes.map((n) => "n:" + n.id)]));
    return;
  }
  if (!MAP) return;
  const tool = { v: "select", 8: "t8", 6: "t6", w: "wall", t: "text" }[k];
  if (tool) return go(() => setTool(tool));
  if (k === "r") return act("turn");
  if (k === "delete" || k === "backspace") return go(() => act("del"));
  if (k === "enter" && WALL) return endWall();
  if (k === "escape") { if (RUN) { RUN = null; return put($("#sm-over"), ""); } if (WALL) return endWall(); if (TOOL !== "select") return setTool("select"); return pick([]); }
  const way = { arrowleft: [-1, 0], arrowright: [1, 0], arrowup: [0, -1], arrowdown: [0, 1] }[k];
  if (way && SEL.size) go(() => { const from = JSON.parse(snapshot()), n = e.shiftKey ? 12 : 1; change(() => movePicked(from, way[0] * n, way[1] * n)); });
});
addEventListener("keyup", (e) => { if (e.key === " ") SPACE = false; });

// ---------- mouse and finger ----------
let DRAG = null, LAST = null, PRESS = null;
function nextLabel(pod) {
  const used = new Set(MAP.tables.filter((t) => (t.pod || null) === (pod || null)).map((t) => t.label));
  let n = 1;
  while (used.has(String(n))) n++;
  return pod ? String(n) : "";
}
function newTable(p) {                   // where the next table would go
  const long = TABLE[TOOL], w = TURNED ? 32 : long, h = TURNED ? long : 32, x = p[0] - w / 2, y = p[1] - h / 2;
  const s = snap({ x, y, r: x + w, b: y + h }, 0, 0, MAP.tables);
  return { x: Math.round((x + s.dx) * 100) / 100, y: Math.round((y + s.dy) * 100) / 100, w, h, guides: s.guides };
}
function corner(p, free) {               // the next corner of a wall: 6-inch steps, straight or slanted by 45 degrees
  let [x, y] = p;
  if (WALL?.length && !free) {
    const [a, b] = WALL[WALL.length - 1], ang = Math.round(Math.atan2(y - b, x - a) / (Math.PI / 4)) * (Math.PI / 4);
    const len = Math.round(Math.hypot(x - a, y - b) / 6) * 6;
    return [Math.round((a + len * Math.cos(ang)) * 100) / 100, Math.round((b + len * Math.sin(ang)) * 100) / 100];
  }
  const near = MAP.walls.flat().find(([a, b]) => Math.hypot(a - x, b - y) < 9 * scale());
  return near ? [...near] : [Math.round(x / 6) * 6, Math.round(y / 6) * 6];
}
function turnAt(p, free) {               // a cable's next corner: straight on or square, unless Alt
  const from = nodeOf(RUN.a), [a, b] = RUN.via.at(-1) || [from.x, from.y], [x, y] = p.map(Math.round);
  return free ? [x, y] : Math.abs(x - a) > Math.abs(y - b) ? [x, b] : [a, y];
}
function hover(e) {
  LAST = e;
  if (!EDIT || !MAP || DRAG) return;
  if (TABLE[TOOL]) {
    const t = newTable(at(e));
    put($("#sm-over"), t.guides + `<rect class="ghost" x="${t.x}" y="${t.y}" width="${t.w}" height="${t.h}" rx="3"/>`);
  } else if (CABLES[TOOL]) {
    if (!RUN) return;
    const from = nodeOf(RUN.a), p = turnAt(at(e), e.altKey), pts = [[from.x, from.y], ...RUN.via, p];
    put($("#sm-over"), line("cable " + TOOL, pts) + `<text class="len" x="${p[0]}" y="${p[1] - 12 * scale()}" font-size="${14 * scale()}">${feet(Wiring.length(pts))}</text>`);
  } else if (TOOL === "wall") {
    const p = corner(at(e), e.altKey), last = WALL?.[WALL.length - 1];
    put($("#sm-over"), `<circle class="ghost" cx="${p[0]}" cy="${p[1]}" r="${4 * scale()}"/>` + (last
      ? `<polyline class="wall sel" points="${[...WALL, p].map((q) => q.join(",")).join(" ")}"/>
         <text class="len" x="${(last[0] + p[0]) / 2}" y="${(last[1] + p[1]) / 2 - 8 * scale()}" font-size="${14 * scale()}">${feet(Math.hypot(p[0] - last[0], p[1] - last[1]))}</text>` : ""));
  }
}
// the second press of a double-click? Pointer events don't count clicks themselves.
function second(e, key) {
  const was = PRESS, two = was && e.button === 0 && was.key === key && e.timeStamp - was.t < 500 && Math.hypot(e.clientX - was.x, e.clientY - was.y) < 7;
  PRESS = two || e.button !== 0 ? null : { t: e.timeStamp, x: e.clientX, y: e.clientY, key };
  return !!two;
}
svg.addEventListener("pointerdown", (e) => {
  svg.focus({ preventScroll: true });
  const p = at(e), key = e.target.closest?.("[data-k]")?.dataset.k, twice = second(e, key);
  if (e.button === 1 || (e.button === 0 && (!EDIT || SPACE || !MAP))) {
    DRAG = { kind: "pan", x: e.clientX, y: e.clientY, view: VIEW, key };
  } else if (e.button !== 0) return;
  else if (TABLE[TOOL]) {
    const { guides, ...t } = newTable(p), mid = (q) => Math.hypot(q.x + q.w / 2 - t.x - t.w / 2, q.y + q.h / 2 - t.y - t.h / 2);
    const near = MAP.tables.filter((q) => q.pod && mid(q) < 170).sort((a, b) => mid(a) - mid(b))[0];
    const n = { id: uid(), ...t, label: nextLabel(near?.pod), pod: near?.pod || null, number: null };
    change(() => MAP.tables.push(n));
    return pick(["t:" + n.id]);
  } else if (TOOL === "wall") {
    if (twice) return endWall();
    (WALL = WALL || []).push(corner(p, e.altKey));
    return hover(e);
  } else if (NODES[TOOL]) {
    const kind = TOOL, same = MAP.nodes.filter((n) => n.kind === kind).length + 1;
    const n = { id: uid(), kind, name: kind === "rack" ? "RACK" : kind === "block" ? "V" + same : String(same), x: Math.round(p[0]), y: Math.round(p[1]), bond: false, note: "", feeds: [], jacks: [] };
    change(() => MAP.nodes.push(n));
    return pick(["n:" + n.id]);
  } else if (CABLES[TOOL]) {
    const hit = key?.startsWith("n:") ? key.slice(2) : null;
    if (!RUN) { if (hit) RUN = { a: hit, via: [] }; else toast("start at a block or a NID"); return; }
    if (hit === RUN.a) return;
    if (!hit) { if (twice) return; RUN.via.push(turnAt(p, e.altKey)); return hover(e); }
    const c = { id: uid(), kind: TOOL, a: RUN.a, b: hit, via: RUN.via, first: null }, end = nodeOf(hit), last = c.via.at(-1);
    if (last && !e.altKey) {              // square into the end
      const [q, w] = c.via.at(-2) || [nodeOf(c.a).x, nodeOf(c.a).y];
      if (last[1] === w && last[0] !== q) last[0] = end.x; else if (last[0] === q) last[1] = end.y;
    }
    const from = nodeOf(c.a);
    if (from.kind === "block" && TOOL !== "rj21") {
      const used = new Set(MAP.cables.filter((x) => x.a === c.a).map((x) => x.first)), count = from.feeds.reduce((s, f) => s + f.count, 0);
      for (let f = 1; f <= count && !c.first; f += 4) if (!used.has(f)) c.first = f;
    }
    RUN = null;
    put($("#sm-over"), "");
    change(() => MAP.cables.push(c));
    return pick(["c:" + c.id]);
  } else if (TOOL === "text") {
    const text = prompt("Text")?.trim();
    if (text) { change(() => MAP.texts.push({ x: Math.round(p[0]), y: Math.round(p[1]), size: 14, text })); pick(["x:" + (MAP.texts.length - 1)]); }
    return setTool("select");
  } else if (key) {
    if (key[0] === "h") {                 // a corner of the picked cable
      const [, id, i] = key.split(":"), c = MAP.cables.find((x) => x.id === id);
      if (twice) return change(() => c.via.splice(Number(i), 1));
      DRAG = { kind: "corner", c, i: Number(i), before: snapshot() };
      return svg.setPointerCapture(e.pointerId);
    }
    if (key[0] === "j") {                 // where a phone's line meets the table
      const [, nid, id] = key.split(":"), j = nodeOf(nid).jacks.find((x) => x.table === id);
      if (twice) return change(() => delete j.at);
      DRAG = { kind: "cord", j, t: MAP.tables.find((t) => t.id === id), before: snapshot() };
      return svg.setPointerCapture(e.pointerId);
    }
    if (twice && key[0] === "c") {
      const c = MAP.cables.find((x) => "c:" + x.id === key), pts = Wiring.path(c, nodeMap());
      const off = (a, b) => {              // how far p is from the piece a-b
        const [dx, dy] = [b[0] - a[0], b[1] - a[1]], u = Math.max(0, Math.min(1, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy || 1)));
        return Math.hypot(a[0] + u * dx - p[0], a[1] + u * dy - p[1]);
      };
      const gaps = pts.slice(1).map((q, i) => off(pts[i], q));
      const i = gaps.indexOf(Math.min(...gaps)), before = snapshot();
      SEL = new Set([key]);
      change(() => c.via.splice(i, 0, p.map(Math.round)));
      DRAG = { kind: "corner", c, i, before };       // held down, it moves at once
      PAST.pop();                                     // one undo for both
      return svg.setPointerCapture(e.pointerId);
    }
    if (twice) {
      const pod = key[0] === "p" ? key.slice(2) : MAP.tables.find((t) => "t:" + t.id === key)?.pod;
      if (pod) return pick(wholePod(pod));
    }
    if (e.shiftKey) return pick([key], true);
    if (!SEL.has(key)) pick([key]);
    const ts = pickedTables(), chosen = new Set(ts);
    DRAG = { kind: "move", p, from: JSON.parse(snapshot()), before: snapshot(), box: ts.length ? boxOf(ts) : null, others: MAP.tables.filter((t) => !chosen.has(t)) };
  } else DRAG = { kind: "lasso", p, add: e.shiftKey };
  svg.setPointerCapture(e.pointerId);
});
svg.addEventListener("pointermove", (e) => {
  if (!DRAG) return hover(e);
  const p = at(e);
  if (DRAG.kind === "pan") {
    const k = DRAG.view.w / innerWidth;
    if (Math.hypot(e.clientX - DRAG.x, e.clientY - DRAG.y) > 4) DRAG.moved = true;
    if (DRAG.moved) { FITTED = false; setView({ ...DRAG.view, x: DRAG.view.x - (e.clientX - DRAG.x) * k, y: DRAG.view.y - (e.clientY - DRAG.y) * k }); }
  } else if (DRAG.kind === "corner") {
    const pts = Wiring.path(DRAG.c, nodeMap()), near = [pts[DRAG.i], pts[DRAG.i + 2]], q = p.map(Math.round);
    if (!e.altKey) near.forEach(([a, b]) => { if (Math.abs(a - q[0]) < 6 * scale()) q[0] = a; if (Math.abs(b - q[1]) < 6 * scale()) q[1] = b; });
    DRAG.c.via[DRAG.i] = q;
    drawWires();
  } else if (DRAG.kind === "cord") {
    const { t, j } = DRAG, half = (v, size) => Math.round(Math.min(size / 2 - 2, Math.max(2 - size / 2, v)));
    j.at = [half(p[0] - t.x - t.w / 2, t.w), half(p[1] - t.y - t.h / 2, t.h)];
    drawWires();
  } else if (DRAG.kind === "move") {
    let dx = p[0] - DRAG.p[0], dy = p[1] - DRAG.p[1], guides = "";
    if (!DRAG.moved && Math.hypot(dx, dy) < 4 * scale()) return;
    DRAG.moved = true;
    if (DRAG.box && !e.altKey) ({ dx, dy, guides } = snap(DRAG.box, dx, dy, DRAG.others));
    movePicked(DRAG.from, dx, dy);
    draw();
    put($("#sm-over"), guides);
  } else {
    const x = Math.min(p[0], DRAG.p[0]), y = Math.min(p[1], DRAG.p[1]), w = Math.abs(p[0] - DRAG.p[0]), h = Math.abs(p[1] - DRAG.p[1]);
    DRAG.box = { x, y, r: x + w, b: y + h };
    put($("#sm-over"), `<rect class="lasso" x="${x}" y="${y}" width="${w}" height="${h}"/>`);
  }
});
function drop(e) {
  const d = DRAG;
  DRAG = null;
  if (!d) return;
  if (d.kind !== "pan") put($("#sm-over"), "");
  if (d.kind === "pan" && !d.moved && !EDIT) showInfo(d.key, e);
  if (d.kind === "corner" || d.kind === "cord") { changed(d.before); draw(); props(); }
  if (d.kind === "move" && d.moved) { changed(d.before); draw(); props(); }
  if (d.kind === "lasso") {
    const b = d.box, inside = (x, y) => x >= b.x && x <= b.r && y >= b.y && y <= b.b;
    pick(!b ? [] : [...MAP.tables.filter((t) => inside(t.x + t.w / 2, t.y + t.h / 2)).map((t) => "t:" + t.id),
      ...MAP.pods.filter((q) => inside(q.x, q.y)).map((q) => "p:" + q.id),
      ...MAP.texts.map((t, i) => (inside(t.x, t.y) ? "x:" + i : "")).filter(Boolean),
      ...(WIRES ? MAP.nodes.filter((n) => inside(n.x, n.y)).map((n) => "n:" + n.id) : []),
      ...MAP.walls.map((w, i) => (w.every(([x, y]) => inside(x, y)) ? "w:" + i : "")).filter(Boolean)], d.add);
  }
}
svg.addEventListener("pointerup", drop);
svg.addEventListener("pointercancel", drop);

// ---------- the bar at the top ----------
function setEdit(on) {
  if (!on) { setTool("select"); SEL.clear(); }
  EDIT = on;
  INFO = null;
  $("#sm-info").hidden = true;
  $("#sm-tools").hidden = $("#sm-props").hidden = !on;
  $("#sm-edit").textContent = on ? "Done" : "Edit";
  if (on) setTool("select");
  awake();
  draw();
  props();
  fit();
}
$("#sm-edit").addEventListener("click", async () => {
  if (EDIT && DIRTY) {
    if (confirm("Save your changes to this map? (Cancel keeps you in the editor)")) {
      try { await save(); } catch (e) { return toast(e.message, true); }
    } else return;
  }
  setEdit(!EDIT);
});
function setWires(on) {
  WIRES = on;
  localStorage.setItem("retro_wiring", on ? "1" : "0");
  if (!on && (NODES[TOOL] || CABLES[TOOL])) setTool("select");
  if (!on) SEL.forEach((k) => { if ("nc".includes(k[0])) SEL.delete(k); });
  $("#sm-wire").classList.toggle("on", on);
  showInfo(null);
  draw();
  props();
}
$("#sm-wire").addEventListener("click", () => setWires(!WIRES));
$("#sm-wire").classList.toggle("on", WIRES);
$("#sm-fit").addEventListener("click", fit);
$("#sm-pick").addEventListener("change", async (e) => {
  if (!e.target.value || !mayDrop()) return picker();
  try { await open(e.target.value); } catch (err) { toast(err.message, true); picker(); }
});
function fullScreen() {
  if (document.fullscreenElement) document.exitFullscreen();
  else document.documentElement.requestFullscreen?.().catch(() => toast("this browser doesn't allow it; F11 does the same", true));
}
$("#sm-full").addEventListener("click", fullScreen);
document.addEventListener("fullscreenchange", () => { $("#sm-full").textContent = document.fullscreenElement ? "Leave full screen" : "Full screen"; });
addEventListener("beforeunload", (e) => { if (DIRTY) e.preventDefault(); });

// left alone for a while, only the map stays
let quietTimer = 0;
function awake() {
  const was = document.body.classList.contains("quiet");
  document.body.classList.remove("quiet");
  if (was && FITTED) fit();
  clearTimeout(quietTimer);
  quietTimer = setTimeout(() => {
    if (EDIT || !MAP || $("#sm-top").contains(document.activeElement) && document.activeElement.tagName === "SELECT") return awake();
    document.body.classList.add("quiet");
    if (FITTED) fit();
  }, 4000);
}
["pointermove", "pointerdown", "keydown"].forEach((n) => addEventListener(n, awake));

async function open(id) {
  const d = await api("/api/showmap" + (id ? "?id=" + encodeURIComponent(id) : ""));
  MAPS = d.maps;
  use(d.map);
  if (d.map) history.replaceState(null, "", "?id=" + encodeURIComponent(d.map.id));
}
async function start() {
  const id = new URLSearchParams(location.search).get("id");
  await open(id);
  if (id && !MAP) await open();          // that one is gone
}
setView({ x: 0, y: 0, w: innerWidth, h: innerHeight });
start().then(awake, (e) => toast(e.message, true));
setInterval(liveTick, 2000);
document.addEventListener("visibilitychange", liveTick);
// another browser may have saved this map
setInterval(async () => {
  if (EDIT || DIRTY || !MAP?.id || document.hidden) return;
  const d = await api("/api/showmap?id=" + encodeURIComponent(MAP.id)).catch(() => null);
  if (d?.map && !EDIT && d.map.rev !== MAP.rev && d.map.id === MAP.id) { MAPS = d.maps; use(d.map); }
}, 20000);
