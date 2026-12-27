"use strict";
// The show map (/map): the floor plan, every table lit like its line's tile on
// the dashboard, and the editor for it. Units are inches, y runs down.
const $ = (s) => document.querySelector(s), $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const svg = $("#sm");
let MAPS = [], MAP = null, LIVE = null;
let EDIT = false, DIRTY = false, TOOL = "select", VIEW = null;
let SEL = new Set();                    // "t:<id>" table, "p:<id>" pod name, "w:<n>" wall, "x:<n>" text
let PAST = [], NEXT = [];               // for undo and redo: maps as JSON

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
  if (!r.ok) throw new Error(d.error || r.statusText);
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
const numberOf = (t) => t.number ?? autoNumber(t);
const feet = (inches) => {
  const n = Math.round(inches);
  return `${Math.floor(n / 12)}'${n % 12 ? `-${n % 12}"` : ""}`;
};

// ---------- drawing ----------
function tableState(t) {
  const n = numberOf(t), x = n && LIVE?.numbers[n];
  if (!n || !LIVE) return { n, cls: "wait", st: "" };
  if (!x) return { n, cls: "none", st: "no line" };
  const cls = x.line?.device ? ["plugged", x.state] : [x.state];     // as on the dashboard
  if (x.stale) cls.push("stale");
  const st = x.state === "connected" ? `${x.direction === "outbound" ? "▶" : "◀"} ${x.peer || "?"}`
    : { offhook: "OFF HOOK", ringing: "RINGING", failed: "FAILED", unregistered: "offline" }[x.state] || "";
  return { n, cls: cls.join(" "), st, x };
}
function tableSvg(t) {
  const s = tableState(t), tall = t.h > t.w, cx = t.x + t.w / 2, cy = t.y + t.h / 2;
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
  if (!MAP) {
    ["#sm-walls", "#sm-tables", "#sm-names", "#sm-over"].forEach((s) => put($(s), ""));
    DRAWN = {};
    $("#sm-empty").textContent = "No show map yet. Press Edit, then Import DXF or start drawing.";
    return;
  }
  const sel = (k) => (SEL.has(k) ? " sel" : "");
  put($("#sm-walls"), MAP.walls.map((w, i) =>
    `<polyline class="wall${sel("w:" + i)}" data-k="w:${i}" points="${w.map((p) => p.join(",")).join(" ")}"/>`).join(""));
  drawTables();
  put($("#sm-names"), MAP.pods.map((p) =>
    `<text class="pod${sel("p:" + p.id)}" data-k="p:${esc(p.id)}" x="${p.x}" y="${p.y}" font-size="24">${esc(p.name || "?")}${
      EDIT ? `<tspan class="pre" x="${p.x}" dy="22" font-size="13">${esc(p.prefix ? p.prefix + "xx" : "no digits")}</tspan>` : ""}</text>`).join("") +
    MAP.texts.map((t, i) =>
      `<text class="note${sel("x:" + i)}" data-k="x:${i}" x="${t.x}" y="${t.y}" font-size="${t.size}">${esc(t.text)}</text>`).join(""));
  status();
}
function status() {
  const all = MAP ? MAP.tables.map(tableState) : [], n = (f) => all.filter(f).length;
  const is = (s) => (x) => x.x?.state === s;
  const tables = n(is("connected")), many = (k, one, more = one + "s") => `${k} ${k === 1 ? one : more}`;
  $("#sm-counts").textContent = !MAP || !LIVE ? "" : [
    many(tables, "table") + " in a call", n(is("ringing")) && `${n(is("ringing"))} ringing`,
    n(is("offhook")) && `${n(is("offhook"))} off hook`, n(is("failed")) && many(n(is("failed")), "failed call"),
    many(n((x) => x.x?.line?.device), "phone") + " found",
    n((x) => x.cls === "none") && many(n((x) => x.cls === "none"), "table") + " without a line"].filter(Boolean).join(" · ");
  $("#sm-bad").textContent = LIVE?.lost || (LIVE?.routers || []).filter((r) => r.error).map((r) => `${r.name} isn't answering`).join(" · ");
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

// a click on a table tells all about its line
let INFO = null;
function showInfo(id, e) {
  const t = MAP?.tables.find((x) => x.id === id), box = $("#sm-info");
  INFO = t ? id : null;
  box.hidden = !t;
  if (!t) return;
  const { n, x, st } = tableState(t), when = (s) => new Date(s * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  const l = x?.line, row = (a, b) => (b ? `<tr><td>${a}</td><td>${esc(b)}</td></tr>` : "");
  const words = { idle: "on hook", offhook: "off the hook", ringing: "ringing", connected: `in a call ${st}`, failed: "the call failed",
    registered: "idle", unregistered: "offline", wait: "asking the router…" };
  box.innerHTML = `<h3>${esc([podOf(t)?.name, t.label && "table " + t.label].filter(Boolean).join(" "))}</h3><table>
    ${row("Number", n || "none")}${row("Now", x ? words[x.state] || x.state : n ? "no router has this number" : "")}
    ${row("Phone", l?.device ? `${l.device}, ${l.how === "registered" ? "registered" : (l.how === "heard" ? "found " : "last used ") + when(l.at)}`
      : l ? "nothing found " + when(l.tested) : x?.kind === "analog" ? "not checked yet" : "")}
    ${row("Line", x ? `${x.router} ${x.where || ""}` : "")}${row("Router says", x?.label)}${row("Table", `${feet(Math.max(t.w, t.h))} × ${feet(Math.min(t.w, t.h))}`)}</table>`;
  if (e) {
    box.style.left = Math.min(e.clientX + 14, innerWidth - box.offsetWidth - 10) + "px";
    box.style.top = Math.min(e.clientY + 14, innerHeight - box.offsetHeight - 10) + "px";
  }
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
const wholePod = (id) => ["p:" + id, ...MAP.tables.filter((t) => t.pod === id).map((t) => "t:" + t.id)];
function movePicked(from, dx, dy) {      // from: the map before the move
  const r = (v) => Math.round(v * 100) / 100;
  MAP.tables.forEach((t, i) => { if (SEL.has("t:" + t.id)) { t.x = r(from.tables[i].x + dx); t.y = r(from.tables[i].y + dy); } });
  MAP.pods.forEach((p, i) => { if (SEL.has("p:" + p.id)) { p.x = r(from.pods[i].x + dx); p.y = r(from.pods[i].y + dy); } });
  MAP.texts.forEach((t, i) => { if (SEL.has("x:" + i)) { t.x = r(from.texts[i].x + dx); t.y = r(from.texts[i].y + dy); } });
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
      <label>Length (in) <input data-f="long" type="number" min="6" value="${Math.max(t.w, t.h)}"></label>
      <label>Depth (in) <input data-f="short" type="number" min="6" value="${Math.min(t.w, t.h)}"></label>`;
  } else if (tables.length > 1) {
    const b = boxOf(tables);
    h += `<h3>${tables.length} tables</h3>${pod ? "" : `<label>Pod ${podSelect(same((t) => t.pod || "") || (tables.some((t) => t.pod) ? undefined : ""))}</label>`}
      <p class="hint">${feet(b.r - b.x)} wide, ${feet(b.b - b.y)} deep</p>`;
  }
  if (texts.length === 1) {
    const t = MAP.texts[texts[0]];
    h += `<h3>Text</h3><label>Words <input data-f="text" value="${esc(t.text)}"></label><label>Height (in) <input data-f="size" type="number" min="1" value="${t.size}"></label>`;
  }
  if (walls.length) h += `<h3>${walls.length === 1 ? "Wall" : walls.length + " walls"}</h3><p class="hint">${feet(walls.reduce((a, i) =>
    a + MAP.walls[i].slice(1).reduce((s, p, n) => s + Math.hypot(p[0] - MAP.walls[i][n][0], p[1] - MAP.walls[i][n][1]), 0), 0))} long</p>`;
  if (!h) h = `<h3>Map</h3><label>Name <input data-f="mapname" value="${esc(MAP.name)}"></label>
    <p class="hint">${MAP.tables.length} tables, ${MAP.pods.length} pods.</p>
    <p class="hint">Click something to change it. Double-click a table for its whole pod. Wheel zooms, middle button or Space moves the view.</p>`;
  if (TWICE.size) h += `<p class="bad">More than one table has: ${esc([...TWICE].join(", "))}</p>`;
  box.innerHTML = h;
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
    else if (f === "pod") tables.forEach((x) => (x.pod = v || null));
    else if (f === "long" || f === "short") t[(f === "long") === (t.w >= t.h) ? "w" : "h"] = Number(v);
    else if (f === "text") text.text = v || text.text;
    else if (f === "size") text.size = Number(v);
    else if (f === "mapname") MAP.name = v || MAP.name;
  });
  if (f === "podname") lookUp(pod);
});

// ---------- editing: buttons and keys ----------
const TABLE = { t8: 96, t6: 72 };
let TURNED = false, WALL = null;         // the table about to be placed stands up; the wall being drawn
function setTool(t) {
  endWall();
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
  MAP = map;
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
  const { id, rev, ...m } = MAP, sent = snapshot();
  const d = await api("/api/showmap/save", { map: { ...m, name }, id: as ? null : id, rev });
  MAPS = d.maps;
  if (snapshot() === sent) MAP = d.map; else Object.assign(MAP, { id: d.map.id, rev: d.map.rev });
  setDirty(snapshot() !== JSON.stringify(d.map));
  picker();
  draw();
  props();
  history.replaceState(null, "", "?id=" + encodeURIComponent(MAP.id));
  toast("map saved");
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
  const k = e.key.toLowerCase(), ctrl = e.ctrlKey || e.metaKey;
  if (k === "f" && !ctrl) return fullScreen();
  if (!EDIT) return;
  const go = (f) => { e.preventDefault(); f(); };
  if (k === " ") return go(() => (SPACE = true));
  if (ctrl) {
    const a = { z: e.shiftKey ? "redo" : "undo", y: "redo", d: "copy", s: "save" }[k];
    if (a) return go(() => act(a));
    if (k === "a" && MAP) return go(() => pick([...MAP.tables.map((t) => "t:" + t.id), ...MAP.pods.map((p) => "p:" + p.id),
      ...MAP.walls.map((_, i) => "w:" + i), ...MAP.texts.map((_, i) => "x:" + i)]));
    return;
  }
  if (!MAP) return;
  const tool = { v: "select", 8: "t8", 6: "t6", w: "wall", t: "text" }[k];
  if (tool) return go(() => setTool(tool));
  if (k === "r") return act("turn");
  if (k === "delete" || k === "backspace") return go(() => act("del"));
  if (k === "enter" && WALL) return endWall();
  if (k === "escape") { if (WALL) return endWall(); if (TOOL !== "select") return setTool("select"); return pick([]); }
  const way = { arrowleft: [-1, 0], arrowright: [1, 0], arrowup: [0, -1], arrowdown: [0, 1] }[k];
  if (way && SEL.size) go(() => { const from = JSON.parse(snapshot()), n = e.shiftKey ? 12 : 1; change(() => movePicked(from, way[0] * n, way[1] * n)); });
});
addEventListener("keyup", (e) => { if (e.key === " ") SPACE = false; });

// ---------- mouse and finger ----------
let DRAG = null, LAST = null;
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
function hover(e) {
  LAST = e;
  if (!EDIT || !MAP || DRAG) return;
  if (TABLE[TOOL]) {
    const t = newTable(at(e));
    put($("#sm-over"), t.guides + `<rect class="ghost" x="${t.x}" y="${t.y}" width="${t.w}" height="${t.h}" rx="3"/>`);
  } else if (TOOL === "wall") {
    const p = corner(at(e), e.altKey), last = WALL?.[WALL.length - 1];
    put($("#sm-over"), `<circle class="ghost" cx="${p[0]}" cy="${p[1]}" r="${4 * scale()}"/>` + (last
      ? `<polyline class="wall sel" points="${[...WALL, p].map((q) => q.join(",")).join(" ")}"/>
         <text class="len" x="${(last[0] + p[0]) / 2}" y="${(last[1] + p[1]) / 2 - 8 * scale()}" font-size="${14 * scale()}">${feet(Math.hypot(p[0] - last[0], p[1] - last[1]))}</text>` : ""));
  }
}
svg.addEventListener("pointerdown", (e) => {
  svg.focus({ preventScroll: true });
  const p = at(e), key = e.target.closest?.("[data-k]")?.dataset.k;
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
    if (e.detail > 1) return endWall();
    (WALL = WALL || []).push(corner(p, e.altKey));
    return hover(e);
  } else if (TOOL === "text") {
    const text = prompt("Text")?.trim();
    if (text) { change(() => MAP.texts.push({ x: Math.round(p[0]), y: Math.round(p[1]), size: 14, text })); pick(["x:" + (MAP.texts.length - 1)]); }
    return setTool("select");
  } else if (key) {
    if (e.detail === 2) {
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
  if (d.kind === "pan" && !d.moved && !EDIT) showInfo(d.key?.startsWith("t:") ? d.key.slice(2) : null, e);
  if (d.kind === "move" && d.moved) { changed(d.before); draw(); props(); }
  if (d.kind === "lasso") {
    const b = d.box, inside = (x, y) => x >= b.x && x <= b.r && y >= b.y && y <= b.b;
    pick(!b ? [] : [...MAP.tables.filter((t) => inside(t.x + t.w / 2, t.y + t.h / 2)).map((t) => "t:" + t.id),
      ...MAP.pods.filter((q) => inside(q.x, q.y)).map((q) => "p:" + q.id),
      ...MAP.texts.map((t, i) => (inside(t.x, t.y) ? "x:" + i : "")).filter(Boolean),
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
