// The wiring on a show map (static/wiring.js):  node tests/test_wiring.js
"use strict";
const assert = require("assert"), W = require("../static/wiring.js");
const tables = Array.from({ length: 8 }, (_, i) => ({ id: "t" + (i + 1), label: String(i + 1), number: null }));
const nid = (id, jacks, more = {}) => ({ id, kind: "nid", name: id, x: 0, y: 0, jacks: jacks.map(([t, on, pos]) => ({ table: "t" + t, on, pos })), ...more });
const block = { id: "B", kind: "block", name: "B", x: 0, y: 0, feeds: [{ router: "R1", port: "2/16", count: 8 }, { router: "R2", port: "2/16", count: 8 }] };
const cable = (id, kind, a, b, first = null) => ({ id, kind, a, b, via: [], first });
const run = (nodes, cables, some = tables) => W.trace({ tables: some, nodes, cables });
const where = (r) => Object.fromEntries(Object.entries(r.tables).map(([t, x]) => [t, x.router && `${x.router} ${x.port}`]));

// two cables through two NIDs, two phones on each trunk
const A = nid("A", [[1, "red", 1], [2, "red", 2], [3, "blue", 1], [4, "blue", 2]]), C = nid("C", [[5, "red", 3], [6, "red", 4], [7, "blue", 3], [8, "blue", 4]]);
const chain = [cable("1", "red", "B", "A", 1), cable("2", "blue", "B", "A", 9), cable("3", "red", "A", "C"), cable("4", "blue", "A", "C")];
let r = run([block, A, C], chain);
assert.deepStrictEqual(r.problems, []);
assert.deepStrictEqual(where(r), { t1: "R1 2/16", t2: "R1 2/17", t3: "R2 2/16", t4: "R2 2/17", t5: "R1 2/18", t6: "R1 2/19", t7: "R2 2/18", t8: "R2 2/19" });

// one cable, bonded: four phones, whatever the trunk
const four = tables.slice(0, 4), D = nid("D", [[1, "red", 1], [2, "red", 2], [3, "blue", 3], [4, "blue", 4]], { bond: true });
r = run([block, D], [cable("1", "blue", "B", "D", 5)], four);
assert.deepStrictEqual([r.problems, where(r)], [[], { t1: "R1 2/20", t2: "R1 2/21", t3: "R1 2/22", t4: "R1 2/23" }]);

assert.deepStrictEqual([Object.values(r.tables).map((t) => t.color), r.colors], [Array(4).fill("blue"), { D: "blue" }]);     // all on the blue one
r = run([block, A, C], chain);
assert.deepStrictEqual(["t1", "t2", "t3", "t4"].map((t) => r.tables[t].color), ["red", "red", "blue", "blue"]);

const wrong = (nodes, cables, text, some) => { const p = run(nodes, cables, some).problems; assert(p.some((x) => x.includes(text)), text + " / " + p.join(" | ")); };
wrong([block, D], [cable("1", "red", "B", "D", 1), cable("2", "blue", "B", "D", 5)], "would be joined", four);
wrong([block, { ...D, bond: false }], [cable("1", "red", "B", "D", 1)], "no blue cable", four);
wrong([block, A, C], chain.slice(0, 3), "C has no blue cable");
wrong([block, A, C], chain.slice(1), "nothing feeds the red cable");
wrong([block, A], chain.slice(0, 2), "no NID for 4 tables: 5, 6, 7, 8");
wrong([block, A, { ...C, jacks: [{ table: "t1", on: "red", pos: 3 }] }], chain, "table 1 is on two jacks");
wrong([block, nid("A", [[1, "red", 1], [2, "red", 1]])], [chain[0]], "share one line, R1 2/16", tables.slice(0, 2));
wrong([block, nid("A", [[1, "red", 1], [2, "red", 2], [3, "red", 3]])], [chain[0]], "3 phones on the red trunk", tables.slice(0, 3));
wrong([block, A], [cable("1", "red", "B", "A", 17), chain[1]], "has no line 17", four);
wrong([block, A, C], [...chain, cable("5", "red", "B", "C", 1)], "go out on two cables");
wrong([block, A, C], [...chain, cable("5", "red", "B", "C", 5)], "two cables feed its red trunk");
wrong([block, A, C], [...chain, cable("5", "red", "C", "A")], "circle");
// lengths: 20 feet and 3 to spare fit a 25-foot cable, 50 and 3 fit none
const far = (x) => W.trace({ tables: [], stock: [50, 25], nodes: [block, { ...nid("A", []), x }], cables: [cable("1", "blue", "B", "A", 5)] });
const sized = (x) => W.size(cable("1", "blue", "B", "A", 5), new Map([["B", block], ["A", { ...nid("A", []), x }]]), [50, 25]);
assert.deepStrictEqual([sized(230), sized(300), sized(600)], [25, 50, null]);
assert.deepStrictEqual(far(300).problems, []);
assert(far(600).problems[0].includes("needs 54', the longest there is has 50'"), far(600).problems[0]);
assert.deepStrictEqual(Object.entries(run([block, A, C], chain).runs).map(([k, v]) => [k, v.first, v.leg]), [["1", 1, 1], ["2", 9, 1], ["3", 1, 2], ["4", 9, 2]]);
wrong([block, A, C, nid("E", [])], [...chain, cable("5", "red", "A", "E")], "more than two red plugs");
wrong([block, A], [cable("1", "red", "B", "A"), chain[1]], "no lines chosen", four);
assert.deepStrictEqual(run([block, D], [cable("1", "red", "B", "D", 1)], [...four, { id: "x", label: "9", number: null, fed: "PBX" }]).problems, []);
assert.deepStrictEqual(run([], []).problems, []);                    // no wiring drawn: nothing to say
assert.deepStrictEqual(run([block, D], [cable("1", "red", "B", "D", 1)], [...four, { id: "x", label: "9", number: "" }]).problems, []);
assert.strictEqual(W.length(W.path({ kind: "rj21", a: "p", b: "q", via: [[30, 0]] }, new Map([["p", { x: 0, y: 0 }], ["q", { x: 30, y: 40 }]]))), 70);
console.log("wiring OK");
