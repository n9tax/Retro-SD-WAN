"use strict";
// The wiring on a show map: which router port reaches which table.
//   node:  {id, kind: rack | block | nid, name, x, y,
//           feeds: [{router, port, count}],     block: its lines 1, 2, 3..., port = the first of them
//           bond,                               nid: both trunks are one cable (BOND TRUNKS jumpers)
//           jacks: [{table, on, pos, at?}]}     nid: phone jack -> trunk red or blue, line 1-4 in it;
//                                               at: where its line meets the table, from the table's middle
//   cable: {id, kind: rj21 | red | blue, a, b, via: [[x, y]], first}
//           from a to b; first: the block's line on its first pair. Red goes on trunk 1, blue on 2.
// map.stock: the lengths of red and blue cable there are, in feet.
// Used by the page and by tests/test_wiring.js.
const Wiring = {
  SPARE: 3,                              // feet a cable needs beyond the way it's drawn: up to the NID, a bit of slack

  portAt(port, n) { return port.replace(/\d+$/, (d) => Number(d) + n); },

  feedOf(block, line) {                  // the block's line -> {router, port}
    let at = 1;
    for (const f of block.feeds || []) {
      if (line >= at && line < at + f.count) return { router: f.router, port: Wiring.portAt(f.port, line - at) };
      at += f.count;
    }
    return null;
  },

  path(cable, nodes) {
    const a = nodes.get(cable.a), b = nodes.get(cable.b);
    return a && b ? [Wiring.end(a, cable.kind), ...cable.via, Wiring.end(b, cable.kind)] : [];
  },
  // red and blue meet a NID side by side
  end(n, kind) { const d = n.kind === "nid" ? { red: -3, blue: 3 }[kind] || 0 : 0; return [n.x + d, n.y + d]; },
  need: (cable, nodes) => Math.ceil(Wiring.length(Wiring.path(cable, nodes)) / 12) + Wiring.SPARE,
  size: (cable, nodes, stock) => [...(stock || [])].sort((a, b) => a - b).find((s) => s >= Wiring.need(cable, nodes)) || null,
  length: (pts) => pts.slice(1).reduce((s, p, i) => s + Math.hypot(p[0] - pts[i][0], p[1] - pts[i][1]), 0),

  // -> {tables: {id: {nid, jack, on, pos, block, line, router, port}}, trunks: {nid: {red, blue}},
  //     runs: {cable: {block, first, leg}}, colors: {bonded nid: its cable}, problems: [text]}
  // the cable a phone is on: a bonded NID's jacks all carry the one that feeds it
  color: (n, j, colors) => (n.bond && colors[n.id]) || j.on,
  trace(map, name = (t) => t.label) {
    const nodes = new Map((map.nodes || []).map((n) => [n.id, n])), cables = map.cables || [];
    const trunks = {}, problems = [], tables = {}, runs = {}, colors = {}, say = (s) => { if (!problems.includes(s)) problems.push(s); };
    const nids = [...nodes.values()].filter((n) => n.kind === "nid");
    nids.forEach((n) => { trunks[n.id] = {}; });
    const span = (f) => `${f.block.name} lines ${f.first}-${f.first + 3}`;
    const queue = [], taken = {};
    for (const c of cables) {
      const from = nodes.get(c.a), to = nodes.get(c.b);
      if (c.kind === "rj21" || from?.kind !== "block") continue;
      if (to?.kind !== "nid") { say(`a ${c.kind} cable from ${from.name} doesn't end at a NID`); continue; }
      if (!c.first) { say(`the ${c.kind} cable from ${from.name} to ${to.name} has no lines chosen`); continue; }
      const key = from.id + ":" + c.first;
      if (taken[key]) say(`${from.name} lines ${c.first}-${c.first + 3} go out on two cables`);
      taken[key] = true;
      queue.push([c, { block: from, first: c.first }, 1]);
    }
    const done = new Set();
    while (queue.length) {
      const [c, feed, leg] = queue.shift(), n = nodes.get(c.b);
      if (done.has(c.id)) { say(`the ${c.kind} cables around ${n.name} go in a circle`); continue; }
      done.add(c.id);
      runs[c.id] = { ...feed, leg };
      const t = trunks[n.id];
      const same = (x) => x && x.block === feed.block && x.first === feed.first;
      if (n.bond) {
        const was = t.red || t.blue;
        if (was && !same(was)) { say(`${n.name} is bonded but gets two cables: ${span(was)} and ${span(feed)} would be joined`); continue; }
        t.red = t.blue = feed;
        colors[n.id] ||= c.kind;           // all four phones are on this one cable
      } else {
        if (t[c.kind] && !same(t[c.kind])) { say(`${n.name}: two cables feed its ${c.kind} trunk, ${span(t[c.kind])} and ${span(feed)}`); continue; }
        t[c.kind] = feed;
      }
      for (const next of cables) {
        if (next.a !== n.id || next.kind === "rj21" || !(next.kind === c.kind || n.bond)) continue;
        if (nodes.get(next.b)?.kind === "nid") queue.push([next, feed, leg + 1]);
      }
    }
    for (const c of cables) {
      const from = nodes.get(c.a), to = nodes.get(c.b);
      if (c.kind !== "rj21" && from?.kind === "nid" && to?.kind === "nid" && !done.has(c.id)) say(`nothing feeds the ${c.kind} cable from ${from.name} to ${to.name}`);
    }
    if (map.stock?.length) for (const c of cables) {
      if (c.kind === "rj21" || !nodes.get(c.a) || !nodes.get(c.b) || Wiring.size(c, nodes, map.stock)) continue;
      say(`the ${c.kind} cable from ${nodes.get(c.a).name} to ${nodes.get(c.b).name} needs ${Wiring.need(c, nodes)}', the longest there is has ${Math.max(...map.stock)}'`);
    }
    for (const n of nids) for (const k of ["red", "blue"]) {
      if (cables.filter((c) => c.kind === k && (c.a === n.id || c.b === n.id)).length > 2) say(`${n.name} has more than two ${k} plugs; there's one in and one out`);
    }
    const byId = new Map(map.tables.map((t) => [t.id, t])), users = {};
    for (const n of nids) {
      const count = { red: 0, blue: 0 };
      (n.jacks || []).forEach((j, i) => {
        const t = byId.get(j.table);
        if (!t) return;
        count[j.on]++;
        if (tables[t.id]) say(`table ${name(t)} is on two jacks: ${nodes.get(tables[t.id].nid).name} and ${n.name}`);
        const feed = trunks[n.id][j.on], line = feed ? feed.first + j.pos - 1 : null, port = feed && Wiring.feedOf(feed.block, line);
        tables[t.id] = { nid: n.id, jack: i, on: j.on, color: Wiring.color(n, j, colors), pos: j.pos, block: feed?.block.id || null, line, router: port?.router || null, port: port?.port || null };
        if (!feed) return say(`${n.name} has no ${j.on} cable for table ${name(t)}`);
        if (!port) return say(`${feed.block.name} has no line ${line} (table ${name(t)})`);
        (users[port.router + " " + port.port] ||= []).push(name(t));
      });
      if (!n.bond) ["red", "blue"].forEach((k) => { if (count[k] > 2) say(`${n.name} has ${count[k]} phones on the ${k} trunk; a NID has two jacks for each, unless it's bonded`); });
    }
    for (const p in users) if (users[p].length > 1) say(`tables ${users[p].join(" and ")} share one line, ${p}`);
    if (nids.length) {
      const none = map.tables.filter((t) => !tables[t.id] && t.number !== "" && !t.fed);
      if (none.length) say(`no NID for ${none.length === 1 ? "table" : none.length + " tables:"} ${none.slice(0, 8).map(name).join(", ")}${none.length > 8 ? "…" : ""}`);
    }
    return { tables, trunks, runs, colors, problems };
  },
};
if (typeof module !== "undefined") module.exports = Wiring;
