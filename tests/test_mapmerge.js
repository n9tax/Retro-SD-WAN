// Two people editing one show map (static/mapmerge.js):  node tests/test_mapmerge.js
"use strict";
const assert = require("assert"), merge = require("../static/mapmerge.js");
const base = { id: "m", rev: 6, name: "Show", stock: [25, 50], walls: [[[0, 0], [9, 0]]], texts: [],
  pods: [{ id: "p", name: "Z", prefix: "94", x: 1, y: 1 }], tables: [{ id: "t", pod: "p", x: 0 }, { id: "u", pod: "p", x: 5 }],
  nodes: [{ id: "a", x: 0, jacks: [] }, { id: "b", x: 9, jacks: [{ table: "t" }] }], cables: [{ id: "c", a: "a", b: "b", via: [] }] };
const edit = (f) => { const m = JSON.parse(JSON.stringify(base)); f(m); return m; };

// they renumber a pod while I bend a cable and move a NID: both stay
const theirs = edit((m) => { m.rev = 7; m.pods[0].prefix = "64"; });
let r = merge(base, edit((m) => { m.cables[0].via.push([4, 4]); m.nodes[1].x = 12; m.pods[0].x = 3; }), theirs);
assert.deepStrictEqual([r.pods[0], r.cables[0].via, r.nodes[1].x], [{ id: "p", name: "Z", prefix: "64", x: 3, y: 1 }, [[4, 4]], 12]);
assert.strictEqual(r.rev, 7);
assert.deepStrictEqual(merge(base, base, theirs), theirs);
// the same thing changed twice: mine
assert.strictEqual(merge(base, edit((m) => (m.pods[0].prefix = "65")), theirs).pods[0].prefix, "65");
// deleted by one, and what hangs on it goes too
r = merge(base, edit((m) => { m.tables.shift(); }), edit((m) => { m.nodes.shift(); m.pods.pop(); }));
assert.deepStrictEqual([r.tables, r.nodes, r.cables], [[{ id: "u", pod: null, x: 5 }], [{ id: "b", x: 9, jacks: [] }], []]);
assert.strictEqual(merge(base, edit((m) => (m.tables[0].x = 2)), edit((m) => m.tables.shift())).tables.find((t) => t.id === "t").x, 2);
const fed = edit((m) => (m.tables[0].fed = "PBX"));
assert.strictEqual(merge(fed, base, fed).tables[0].fed, undefined);
assert.strictEqual(merge(base, base, fed).tables[0].fed, "PBX");
// new things and walls from both sides
r = merge(base, edit((m) => { m.walls = [[[1, 1], [2, 2]]]; m.tables.push({ id: "n1", pod: null }); }), edit((m) => { m.walls.push([[3, 3], [4, 4]]); m.tables.push({ id: "n2", pod: null }); }));
assert.deepStrictEqual([r.walls, r.tables.map((t) => t.id)], [[[[3, 3], [4, 4]], [[1, 1], [2, 2]]], ["t", "u", "n2", "n1"]]);
console.log("map merge OK");
