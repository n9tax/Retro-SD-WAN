// What the map promises, run against the real static/map.js with the DOM
// stubbed out:  node tests/test_layout.js [data/netmap.json]
//
// - no two devices overlap, no link is flatter than NM_MIN_ANGLE;
// - parallel links become one pipe, same-member segments one bubble;
// - a device discovered later is added without moving anything else;
// - the View menu hides kinds of things.
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const STATIC = path.join(__dirname, "..", "static");
const el = new Proxy(function () {}, {
  get: (t, p) => {
    if (p === Symbol.toPrimitive) return () => "";
    if (p === "value" || p === "textContent" || p === "innerHTML") return "";
    if (p === "options") return [];
    if (p === "dataset" || p === "style") return {};
    if (p === "classList") return { add() {}, remove() {}, toggle() {}, contains() { return false; } };
    if (p === "clientWidth") return 1400;
    if (p === "clientHeight") return 800;
    return el;
  },
  apply: () => el,
  set: () => true,
});
const ctx = {
  document: { querySelector: () => el, querySelectorAll: () => [], hidden: false,
              addEventListener() {}, documentElement: el, body: el },
  ResizeObserver: function () { return { observe() {} }; },
  localStorage: { getItem: () => null, setItem() {} },
  window: {}, history: { replaceState() {} }, location: { hash: "" },
  fetch: () => new Promise(() => {}), setInterval() {}, setTimeout() {}, clearTimeout() {},
  requestAnimationFrame() {}, console, Event: function () {}, alert() {}, confirm: () => true,
  Date, Math, JSON, Map, Set, Proxy, RegExp, Number, String, Object, Array,
};
vm.createContext(ctx);
for (const f of ["app.js", "map.js"])
  vm.runInContext(fs.readFileSync(path.join(STATIC, f), "utf8"), ctx, { filename: f });

let failed = false;
function report(name, bad, note = "") {
  console.log(`${bad.length ? "FAIL" : "PASS"} ${name}${note ? ": " + note : ""}`);
  for (const b of bad.slice(0, 10)) console.log("   " + b);
  if (bad.length) failed = true;
}

function net() {
  const nodes = [], edges = [];
  let n = 0;
  return {
    nodes, edges,
    node: (key, kind, managed = true) =>
      nodes.push({ key, kind, label: key, hostname: key, managed, online: true, detail: [], ips: [] }),
    edge: (a, b, labels = [], kind = "link", ai = `Gi0/${n++ % 48}`, bi = `Gi1/0/${n % 48}`) =>
      edges.push({ a, b, a_if: ai, b_if: bi, kind, labels, via: ["cdp"] }),
  };
}

// at home: a voice router, a switch full of phones, a couple of routers on
// a ring, UniFi gear, the internet
function home() {
  const g = net();
  for (const r of ["BELL-VG", "OFFICE-RT", "CLUB-RT", "BARN-RT"]) g.node(r, "router");
  for (const s of ["CORE-SW", "BENCH-SW", "OFFICE-SW"]) g.node(s, "switch");
  g.edge("BELL-VG", "CORE-SW", ["172.20.10.0/24", "172.20.20.0/24"]);
  g.edge("CORE-SW", "BENCH-SW");
  g.edge("BELL-VG", "OFFICE-RT", ["172.30.0.0/30"]);
  g.edge("OFFICE-RT", "CLUB-RT", ["172.30.0.4/30"]);
  g.edge("CLUB-RT", "BARN-RT", ["172.30.0.8/30"]);
  g.edge("BARN-RT", "BELL-VG", ["172.30.0.20/30"]);
  g.edge("OFFICE-RT", "OFFICE-SW");
  for (let i = 0; i < 14; i++) { g.node(`SEP00AABBCC32${10 + i}`, "phone", false); g.edge("CORE-SW", `SEP00AABBCC32${10 + i}`); }
  for (let i = 0; i < 4; i++) { g.node(`AP-${i}`, "host", false); g.edge("BENCH-SW", `AP-${i}`); }
  g.node("cloud:default:203.0.113.1", "cloud", false);
  g.edge("BELL-VG", "cloud:default:203.0.113.1", ["0.0.0.0/0"], "link", "", "");
  g.node("net:172.23.0.0/24", "lan", false);
  for (const r of ["BELL-VG", "OFFICE-RT", "CLUB-RT"]) g.edge(r, "net:172.23.0.0/24", [], "member");
  g.node("LONELY-PC", "host", false);
  return { nodes: g.nodes, edges: g.edges };
}

// a computer show: a provider router, ten exhibitors' routers each with a
// switch and some phones, all trunked to one core
function show() {
  const g = net();
  g.node("PROVIDER", "router"); g.node("SHOW-CORE", "switch");
  g.edge("PROVIDER", "SHOW-CORE", ["198.51.100.0/24"]);
  for (let t = 1; t <= 10; t++) {
    g.node(`TABLE${t}-RT`, "router"); g.node(`TABLE${t}-SW`, "switch");
    g.edge("SHOW-CORE", `TABLE${t}-RT`, [`172.24.${t}.0/24`]);
    g.edge(`TABLE${t}-RT`, `TABLE${t}-SW`);
    for (let p = 0; p < t % 5; p++) { g.node(`T${t}-PHONE${p}`, "phone", false); g.edge(`TABLE${t}-SW`, `T${t}-PHONE${p}`); }
    if (t > 1) g.edge(`TABLE${t - 1}-RT`, `TABLE${t}-RT`, [`172.25.${t}.0/30`]);
  }
  g.node("cloud:default:203.0.113.9", "cloud", false);
  g.edge("PROVIDER", "cloud:default:203.0.113.9", ["0.0.0.0/0"], "link", "", "");
  return { nodes: g.nodes, edges: g.edges };
}

function check(name, graph) {
  const r = vm.runInContext(`(() => {
    NM = { graph: ${JSON.stringify(graph)} };
    NM_POS = {};
    NM_VM = nmModel();
    nmEnsurePositions(true);
    nmRender();                                   // must not throw either
    const out = { bad: [], minAngle: 90, under: 0, nodes: NM_VM.nodes.size, edges: NM_VM.edges.length };
    const vs = [...NM_VM.nodes.values()];
    for (const v of vs) if (!NM_POS[v.key] || !isFinite(NM_POS[v.key].x + NM_POS[v.key].y)) out.bad.push("no place for " + v.key);
    for (const e of NM_VM.edges) {
      const a = NM_POS[e.a], b = NM_POS[e.b];
      const ang = Math.atan2(Math.abs(b.y - a.y), Math.abs(b.x - a.x)) * 180 / Math.PI;
      out.minAngle = Math.min(out.minAngle, ang);
      if (ang < NM_MIN_ANGLE - 0.5) out.bad.push("flat link " + e.a + " - " + e.b + " " + ang.toFixed(1));
      for (const v of vs) if (v.key !== e.a && v.key !== e.b && nmSegHits(a, b, nmRect(v, 1))) out.under++;
    }
    for (let i = 0; i < vs.length; i++) for (let j = i + 1; j < vs.length; j++)
      if (nmOverlap(nmRect(vs[i], 2), nmRect(vs[j], 2)) > 0) out.bad.push("overlap " + vs[i].key + " / " + vs[j].key);
    const xs = vs.map((v) => NM_POS[v.key].x), ys = vs.map((v) => NM_POS[v.key].y);
    out.extent = Math.round(Math.max(...xs) - Math.min(...xs)) + " x " + Math.round(Math.max(...ys) - Math.min(...ys));
    return out;
  })()`, ctx);
  report(name, r.bad, `${r.nodes} nodes, ${r.edges} lines, flattest ${r.minAngle.toFixed(1)}°, ` +
    `${r.under} lines under a device, extent ${r.extent}`);
}

const stored = process.argv[2];
if (stored) check("discovered map", JSON.parse(fs.readFileSync(stored, "utf8")).graph);
check("home network", home());
check("show network", show());

// something new appears: it lands beside its neighbour, nothing else moves
{
  const g = home();
  const r = vm.runInContext(`(() => {
    NM = { graph: ${JSON.stringify(g)} };
    NM_POS = {}; NM_VM = nmModel(); nmEnsurePositions(true);
    const before = JSON.parse(JSON.stringify(NM_POS));
    const mk = (key, kind) => ({ key, kind, label: key, hostname: key, managed: false, online: true, detail: [], ips: [] });
    NM.graph.nodes.push(mk("NEW-PHONE", "phone"), mk("NEW-SW", "switch"), mk("BEHIND-IT", "host"), mk("STRAY", "host"));
    const l = (a, b) => ({ a, b, a_if: "x", b_if: "y", kind: "link", labels: [], via: ["cdp"] });
    NM.graph.edges.push(l("BENCH-SW", "NEW-PHONE"), l("OFFICE-RT", "NEW-SW"), l("NEW-SW", "BEHIND-IT"));
    NM_VM = nmModel();
    const changed = nmEnsurePositions(false);
    const bad = [];
    if (!changed) bad.push("not reported as changed (so never saved)");
    for (const [k, p] of Object.entries(before)) if (NM_POS[k].x !== p.x || NM_POS[k].y !== p.y) bad.push(k + " moved");
    const vs = [...NM_VM.nodes.values()];
    for (const k of ["NEW-PHONE", "NEW-SW", "BEHIND-IT", "STRAY"]) {
      if (!NM_POS[k]) { bad.push(k + " has no place"); continue; }
      for (const v of vs) if (v.key !== k && nmOverlap(nmRect(NM_VM.nodes.get(k)), nmRect(v)) > 0) bad.push(k + " sits on " + v.key);
    }
    const d = Math.hypot(NM_POS["NEW-PHONE"].x - NM_POS["BENCH-SW"].x, NM_POS["NEW-PHONE"].y - NM_POS["BENCH-SW"].y);
    if (d > 600) bad.push("the new phone landed " + Math.round(d) + " away from its switch");
    if (nmEnsurePositions(false)) bad.push("a second look changed something");
    return bad;
  })()`, ctx);
  report("newcomers", r);
}

// pipes: parallel links -> one pipe; a trunk with many networks -> a pipe;
// shared segments with the same members -> one bubble listing every network
{
  const g = net();
  g.node("A", "router"); g.node("B", "router"); g.node("SW", "switch");
  for (const k of ["net:10.1.1.0/24", "net:10.1.2.0/24", "net:10.1.3.0/24"]) g.node(k, "lan", false);
  g.edge("A", "B", [], "link", "Gi0/1", "Gi0/1");
  g.edge("A", "B", [], "link", "Gi0/2", "Gi0/2");
  g.edge("B", "A", [], "link", "Gi0/3", "Gi0/3");
  g.edge("A", "SW", ["10.9.1.0/24", "10.9.2.0/24", "10.9.3.0/24", "10.9.4.0/24", "10.9.5.0/24"], "link", "Gi0/4", "Gi1/0/1");
  g.edge("B", "SW", ["10.9.9.0/24"], "link", "Gi0/5", "Gi1/0/2");
  for (const d of ["A", "B", "SW"]) {
    g.edge(d, "net:10.1.1.0/24", [], "member", "Tu1", "");
    g.edge(d, "net:10.1.2.0/24", [], "member", "Tu2", "");
  }
  g.edge("A", "net:10.1.3.0/24", [], "member", "Tu3", "");
  g.edge("B", "net:10.1.3.0/24", [], "member", "Tu3", "");
  const m = vm.runInContext(`(() => {
    NM = { graph: ${JSON.stringify({ nodes: g.nodes, edges: g.edges })} };
    const m = NM_VM = nmModel();
    return { nodes: [...m.nodes.keys()], nets: m.nodes.get("net:10.1.1.0/24").nets,
             edges: m.edges.map((e) => [e.a, e.b, !!e.pipe, e.parts ? e.parts.length : 1, e.pipe ? nmPipeTag(e) : ""]) };
  })()`, ctx);
  const find = (a, b) => m.edges.find((e) => (e[0] === a && e[1] === b) || (e[0] === b && e[1] === a));
  const bad = [];
  if (m.nodes.includes("net:10.1.2.0/24")) bad.push("same-member segments not folded");
  if (!m.nodes.includes("net:10.1.3.0/24")) bad.push("a segment with other members was folded");
  if (m.nets.length !== 2) bad.push("nets " + m.nets);
  if (find("A", "B")?.[4] !== "3 links") bad.push("parallel links: " + find("A", "B"));
  if (find("A", "SW")?.[4] !== "5 networks") bad.push("trunk: " + find("A", "SW"));
  if (find("B", "SW")?.[2]) bad.push("a one-network link became a pipe");
  if (find("A", "net:10.1.1.0/24")?.[4] !== "2 links · 2 networks") bad.push("member pipe: " + find("A", "net:10.1.1.0/24"));
  report("pipes", bad, `${m.edges.length} lines from ${g.edges.length} links`);
}

// the View menu
{
  const r = vm.runInContext(`(() => {
    const n = (kind, managed) => ({ kind, n: { managed } });
    const all = [n("router", true), n("host", false), n("phone", false), n("lan", false), n("cloud", false)];
    const look = () => all.map((v) => nmVisibleNode(v) ? 1 : 0).join("");
    const out = [look()];
    for (const k of ["unmanaged", "phones", "segments", "clouds"]) { NM_OPT[k] = false; out.push(look()); NM_OPT[k] = true; }
    NM_OPT.l3 = false; out.push([nmVisibleEdge({ kind: "l3" }), nmVisibleEdge({ kind: "link" })].join()); NM_OPT.l3 = true;
    return out.join(" ");
  })()`, ctx);
  const want = "11111 10111 11011 11101 11110 false,true";
  report("view menu", r === want ? [] : [`got ${r}, want ${want}`]);
}
console.log(failed ? "FAILED" : "ALL PASS");
if (failed) process.exitCode = 1;
