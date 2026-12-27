"use strict";
// Two people changed the same show map: put both sets of changes together.
// base: the map both started from. Where both changed the same thing, mine wins.
const mapMerge = (base, mine, theirs) => {
  const is = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const fields = (b, m, t) => {            // what I didn't touch comes from them
    const out = { ...t };
    for (const k in m) if (!is(m[k], b?.[k])) out[k] = m[k];
    for (const k in b) if (!(k in m)) delete out[k];           // I took it away
    return out;
  };
  const byId = (key) => {
    const [b, m, t] = [base, mine, theirs].map((x) => new Map((x[key] || []).map((y) => [y.id, y]))), out = [];
    for (const id of new Set([...t.keys(), ...m.keys()])) {
      const [x, y, z] = [b.get(id), m.get(id), t.get(id)];
      if (y && z) out.push(fields(x, y, z));
      else if (!x || (y && !is(x, y))) out.push(y || z);        // new, or they deleted what I changed
    }
    return out;
  };
  const loose = (key) => {                 // walls and texts have no id: whole ones come and go
    const [b, m, t] = [base, mine, theirs].map((x) => x[key] || []), has = (list, x) => list.some((y) => is(x, y));
    return [...t.filter((x) => !has(b, x) || has(m, x)), ...m.filter((x) => !has(b, x) && !has(t, x))];
  };
  const out = { ...fields(base, mine, theirs), walls: loose("walls"), texts: loose("texts") };
  ["pods", "tables", "nodes", "cables"].forEach((k) => (out[k] = byId(k)));
  const ids = (k) => new Set(out[k].map((x) => x.id)), pods = ids("pods"), tables = ids("tables"), nodes = ids("nodes");
  out.tables = out.tables.map((t) => (t.pod && !pods.has(t.pod) ? { ...t, pod: null } : t));
  out.nodes = out.nodes.map((n) => ({ ...n, jacks: n.jacks.filter((j) => tables.has(j.table)) }));
  out.cables = out.cables.filter((c) => nodes.has(c.a) && nodes.has(c.b));
  return out;
};
if (typeof module !== "undefined") module.exports = mapMerge;
