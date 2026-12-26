"use strict";
// ---------- call audit: can everything call everything? ----------
let CA = null;             // /api/callaudit: settings and the last report
let CA_SYS = [];           // outside systems being edited
let CK = [];               // circuits being edited
let CK_CODES = {};         // place -> code typed by the user
let CK_VIEW = { rows: [], places: [], loose: [] };   // what the server worked out
let CA_REP = null;         // the report on screen

const CA_WORD = { fail: ["fails", "fail"], warn: ["fails some of the time", "fail some of the time"],
                  down: ["waits for something that's down", "wait for something that's down"] };
const caPlural = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : many || one + "s"}`;
const caCut = (s, n = 90) => s.length > n
  ? `<span title="${esc(s)}">${esc(s.slice(0, n))}…</span>` : esc(s);

async function loadCallAudit() {
  CA = await api("/api/callaudit");
  ckLoad(CA.config, CA.circuits);
  const sel = $("#ca-dev"), old = sel.value;
  sel.innerHTML = `<option value="">(already set up)</option>` +
    CA.routers.map((r) => `<option value="${esc(r.id)}">${esc(r.name)}</option>`).join("");
  sel.value = old;
  if (CA.last) renderCaReport(CA.last);
}

// ---------- results ----------
// T1s that were up at the audit and still aren't on a circuit
const caUnlisted = (r) => (r.unlisted || []).filter((l) => !CK.some((c) => ["a", "z"].some((e) =>
  c[e].place === l.place && c[e].port === l.port)));

function renderCaReport(r) {
  CA_REP = r;
  renderCaRouters(r);
  if (r.circuits) {                      // state and labels changed, edits stay
    CK_VIEW = r.circuits;
    renderCircuits();
  }
  $("#ca-when").textContent = `last checked ${fmtWhen(r.t)}`;
  $("#ca-results").hidden = false;
  $("#ca-title").textContent = r.number
    ? (r.added ? `If ${r.number} were added to ${r.added.name}` : `Calls to and from ${r.number}`)
    : "Result";
  const s = r.summary, all = s.ok + s.down + s.warn + s.fail;
  const bits = [["fail", s.fail], ["warn", s.warn], ["down", s.down]].filter((x) => x[1])
    .map(([k, n]) => `<span class="ca-${k}">${n.toLocaleString()} ${CA_WORD[k][n === 1 ? 0 : 1]}</span>`);
  $("#ca-summary").innerHTML = !all ? "There were no calls to check. Add your circuits below."
    : !bits.length ? `<span class="ca-ok">All ${caPlural(all, "call")} would get through.</span>`
    : `Of ${caPlural(all, "possible call")}, <span class="ca-ok">${s.ok.toLocaleString()} ${s.ok === 1 ? "gets" : "get"} through</span>, ` +
      bits.join(", ") + ".";
  const P = r.places, from = P.map((_, i) => i).filter((i) => r.cells.some((c) => c.from === i));
  const to = P.map((_, i) => i).filter((i) => r.cells.some((c) => c.to === i));
  $("#ca-matrix").innerHTML = !from.length ? "" :
    `<thead><tr><th>From \\ To</th>${to.map((i) =>
      `<th title="${esc(P[i].list)}">${esc(P[i].name)}<br><span class="dim">${caPlural(P[i].numbers, "number")}</span></th>`).join("")}</tr></thead>
     <tbody>${from.map((f) => `<tr><td>${esc(P[f].name)}</td>${to.map((t) => {
      const c = r.cells.find((x) => x.from === f && x.to === t);
      if (!c) return `<td class="dim">–</td>`;
      const n = c.ok + c.down + c.warn + c.fail;
      const k = c.fail ? "fail" : c.warn ? "warn" : c.down ? "down" : "ok";
      return `<td class="ca-cell ca-${k}">${k === "ok" ? "all OK" : k === "down" ? "down"
        : c.ok ? `${(n - c.ok).toLocaleString()} of ${n.toLocaleString()} fail` : "none get through"}</td>`;
    }).join("")}</tr>`).join("")}</tbody>`;
  const loose = caUnlisted(r);
  $("#ca-notes").innerHTML = (loose.length && !r.number ? `<p class="ca-warnline">${caPlural(loose.length, "T1 is", "T1s are")} up but
      not in the circuit list, so a call over ${loose.length === 1 ? "it" : "them"} counts as failing.
      <button class="small accent" id="ca-find">Find where the T1s go</button></p>` : "") +
    (r.islands || []).map((x) => `<p class="hint">${esc(x.name)} has no circuit to any router, so its
      ${caPlural(x.numbers, "number")} aren't checked. Add the circuit below when there is one.</p>`).join("");
  $("#ca-find")?.addEventListener("click", (e) => ckFind(e.target));
  $("#ca-wrong").hidden = !(r.issues.length + r.warnings.length);
  $("#ca-issues").innerHTML = r.issues.map(caIssue).join("") +
    r.warnings.map((w) => `<p class="hint">${esc(w)}</p>`).join("");
  renderCaFix(r);
  $("#ca-from-list").innerHTML = P.filter((p) => p.kind === "sys").map((p) =>
    `<option value="sys:${esc(p.id)}">${esc(p.name)}</option>`).join("");
}

function caHops(hops) {
  return hops.map((h) => `<div class="trace-hop"><span class="pat">${esc(h.router)}</span>
    <span>${esc(h.text)}</span></div>`).join("");
}

function caIssue(i) {
  const who = i.from && i.to ? `${esc(i.from)} → ${esc(i.to)}` : esc(i.from || "");
  const nums = [i.src_text && i.dst_text ? `${caCut(i.src_text)} calling ${caCut(i.dst_text)}`
    : caCut(i.dst_text || i.src_text || "")].filter(Boolean).join("");
  return `<details class="ca-issue"><summary><span class="ca-tag ca-${i.status}">${esc(i.title)}</span>
      <b>${who}</b> ${esc(i.reason)}${i.count > 1 && i.from ? ` <span class="dim">(${caPlural(i.count, "call")})</span>` : ""}
      ${nums ? `<div class="ca-nums">${nums}</div>` : ""}</summary>
    ${i.hops.length ? `<div class="trace-num">${caHops(i.hops)}</div>` : ""}</details>`;
}

function renderCaRouters(r) {
  $("#ca-routers").innerHTML = r.routers.map((x) => x.how === "live" ? "" :
    `<p class="ca-warnline">${esc(x.name)} ${x.how === "backup"
      ? `didn't answer, so this uses its backup from ${fmtWhen(x.t)}`
      : "couldn't be read and has no backup, so its phones aren't in this check"}.
      <span class="dim">${esc(x.error || "")}</span></p>`).join("");
}

function renderCaFix(r) {
  const f = r.fix, add = r.added ? [{ ...r.added, line: true }] : [];
  const blocks = [...add, ...f.commands];
  $("#ca-fix").hidden = !blocks.length;
  if (!blocks.length) return;
  const a = f.after, send = !r.number;
  $("#ca-fix-note").textContent = (!f.commands.length
    ? "The number needs only its own line; the existing trunk patterns already cover it."
    : `The audit was repeated on paper with all of these in place: ` +
      (a.fail + a.warn ? `${caPlural(a.fail + a.warn, "call")} would still fail (see below).`
        : "every call then gets through" + (a.down ? " once the links that are down come up." : ".")) +
      " Nothing is sent until you press Send.") +
    (r.added && !r.added.jack ? " There is no free analog jack on that router, so replace port 9/9/9." : "");
  const blind = caUnlisted(r).length && send
    ? `${caPlural(caUnlisted(r).length, "live T1 isn't", "live T1s aren't")} in the circuit list, so these suggestions don't take ${caUnlisted(r).length === 1 ? "it" : "them"} into account.` : "";
  const cautions = [...(blind ? [blind + " Find where the T1s go before you send anything."] : []), ...f.cautions];
  $("#ca-fix-out").innerHTML = (cautions.length ? `<h3>Read this first</h3>` : "") +
    cautions.map((c) => `<p class="ca-warnline">${esc(c)}</p>`).join("") + blocks.map((b, n) =>
    `<h3>${esc(b.name)}${b.line ? " — the new line" : ""}
      ${send ? `<button class="small accent" data-ca-send="${n}">Send to ${esc(b.name)}</button>` : ""}
      <button class="small" data-ca-copy="${n}">copy</button></h3>
     <pre class="mono-block">${esc(b.commands.join("\n"))}</pre>`).join("") +
    (a && a.fail + a.warn ? `<h3>Still failing afterwards</h3>` + f.left.filter((i) =>
      i.status !== "down").map(caIssue).join("") : "");
  $$("#ca-fix-out [data-ca-send]").forEach((btn) => btn.addEventListener("click", () => {
    const b = blocks[Number(btn.dataset.caSend)];
    if (!confirm((blind ? blind + "\n\n" : "") + `Send these ${b.commands.length} lines to ${b.name}? Its config is backed up first. ` +
      "The change is live at once, but lost at a reboot until you press Save to NVRAM.")) return;
    busy(btn, async () => {
      const a = await api("/api/callaudit/apply", { body: { router: b.device, t: r.t } });
      toast(a.ok ? `${b.name} has them. Check again when you've sent the rest`
        : `${b.name} refused: ${a.errors.map((e) => e.command).join("; ")}`, !a.ok);
      return a.ok;
    }).then((ok) => { if (ok) { btn.disabled = true; btn.textContent = "sent"; } }).catch(() => {});
  }));
  $$("#ca-fix-out [data-ca-copy]").forEach((btn) => btn.addEventListener("click", () => {
    const text = blocks[Number(btn.dataset.caCopy)].commands.join("\n");
    const t = document.createElement("textarea");     // the app is plain http: no clipboard API
    t.value = text;
    document.body.appendChild(t);
    t.select();
    document.execCommand("copy");
    t.remove();
    toast("copied");
  }));
}

const caRun = (btn, body) => busy(btn, async () => {
  $("#ca-fix").hidden = true;
  const r = await api("/api/callaudit/run", { body });
  renderCaReport(r);
  $("#ca-results").scrollIntoView({ behavior: "smooth", block: "nearest" });
}).catch(() => {});
$("#ca-run").addEventListener("click", (e) => caRun(e.target, { refresh: true }));
$("#ca-again").addEventListener("click", (e) => caRun(e.target, {}));
$("#ca-one").addEventListener("click", (e) => {
  const number = $("#ca-num").value.trim();
  if (!number) return toast("enter a number first", true);
  caRun(e.target, { number, add_to: $("#ca-dev").value });
});

$("#ca-trace").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/callaudit/trace", { body: { from: $("#ca-from").value.trim(),
                                                      to: $("#ca-to").value.trim() } });
  $("#ca-trace-out").innerHTML = r.paths.map((p) => `<div class="trace-num">
    <div class="th"><b>${esc(r.to)}</b><span class="ca-tag ca-${p.status}">${esc(p.reason)}</span></div>
    ${caHops(p.hops)}</div>`).join("");
}).catch(() => {}));

// ---------- circuits ----------
const ckCopy = (x) => JSON.parse(JSON.stringify(x));

function ckLoad(config, view) {
  CA_SYS = ckCopy(config.systems);
  CK = ckCopy(config.circuits);
  CK_CODES = { ...config.codes };
  CK_VIEW = view;
  renderCircuits();
  renderCaSystems();
}

/* everything a circuit can end on, including systems not saved yet */
function ckPlaces() {
  const dev = CK_VIEW.places.filter((p) => p.place.startsWith("dev:"));
  return [...dev, ...CA_SYS.map((s) => {
    const place = "sys:" + s.id;
    return { ...(CK_VIEW.places.find((p) => p.place === place) || { place, code: "?" }), name: s.name || "(no name yet)" };
  })];
}

function ckEnd(n, e, c, places) {
  const p = places.find((x) => x.place === c[e].place);
  const list = p && p.ports && p.ports[c.type];
  const opt = [["", "pick…"], ...places.map((x) => [x.place, x.name])];
  return `<select data-ck="${n}" data-e="${e}" data-k="place">${opt.map(([v, t]) =>
      `<option value="${esc(v)}" ${v === c[e].place ? "selected" : ""}>${esc(t)}</option>`).join("")}</select>
    <input data-ck="${n}" data-e="${e}" data-k="port" value="${esc(c[e].port)}" placeholder="port" style="width:7em"
      ${list ? `list="ck-l-${n}${e}"` : ""}>${list ? `<datalist id="ck-l-${n}${e}">${list.map((x) =>
      `<option value="${esc(x)}">`).join("")}</datalist>` : ""}`;
}

function renderCircuits() {
  const places = ckPlaces(), rowOf = (num) => CK_VIEW.rows.find((r) => r.num === Number(num));
  const state = (r) => !r || !r.up ? `<span class="dim">?</span>`
    : r.up === "up" ? `<span class="ca-ok">up</span>` : r.up === "part" ? `<span class="ca-warn">partly up</span>`
    : `<span class="ca-fail">down</span>`;
  const labels = (r) => !r || !r.labels.all ? `<span class="dim">–</span>`
    : r.labels.ok === r.labels.all ? `<span class="ca-ok">done</span>` : `${r.labels.ok} of ${r.labels.all}`;
  const rides = (r) => !r ? "" : r.rides.map((x) => `<div class="ck-ride">${esc(x.id)}
      <span class="dim">channels ${esc(x.slots)}${x.state ? " · " + x.state : ""}</span></div>`).join("") +
    r.problems.map((p) => `<div class="ca-warnline">${esc(p)}</div>`).join("");
  const mine = CK.map((c, n) => {
    const r = c.num ? rowOf(c.num) : null;
    return `<tr><td><b>${r ? esc(r.id) : "new"}</b>${rides(r)}</td>
      <td><select data-ck="${n}" data-k="type">${["T1", "SIP", "ETH", "OTHER"].map((t) =>
        `<option ${t === c.type ? "selected" : ""}>${t}</option>`).join("")}</select></td>
      <td>${ckEnd(n, "a", c, places)}</td><td>${ckEnd(n, "z", c, places)}</td>
      <td>${state(r)}</td><td>${labels(r)}</td>
      <td><input data-ck="${n}" data-k="note" value="${esc(c.note || "")}" style="width:9em"></td>
      <td><button class="small danger" data-ck-del="${n}">remove</button></td></tr>`;
  });
  const name = (x) => esc((places.find((p) => p.place === x.place) || {}).name || x.place) + " " + esc(x.port);
  const found = CK_VIEW.rows.filter((r) => r.found && !CK.some((c) => c.num === r.num)).map((r) =>
    `<tr><td><b>${esc(r.id)}</b>${rides(r)}</td><td>${r.type}</td><td>${name(r.a)}</td><td>${name(r.z)}</td>
      <td>${state(r)}</td><td>${labels(r)}</td><td class="dim">read from the routers</td>
      <td><button class="small" data-ck-keep="${r.num}">keep</button></td></tr>`);
  $("#ck-table tbody").innerHTML = [...mine, ...found].join("") ||
    `<tr><td colspan="8" class="dim">none yet</td></tr>`;
  const loose = CK_VIEW.loose.filter((l) => !CK.some((c) => ["a", "z"].some((e) =>
    c[e].place === l.place && c[e].port === l.port)));
  $("#ck-loose").innerHTML = loose.map((l, n) => `<p class="ca-warnline">${esc(l.name)} T1 ${esc(l.port)}
    (${esc(l.rides.join(", "))}) isn't on a circuit. <button class="small" data-ck-loose="${n}">add it</button></p>`).join("");
  $("#ck-codes").innerHTML = places.map((p) => `<label>${esc(p.name)}
    <input data-ck-code="${esc(p.place)}" value="${esc(CK_CODES[p.place] || "")}" placeholder="${esc(p.code)}"
      maxlength="12" style="width:9em;text-transform:uppercase"></label>`).join("");

  $$("#ck-table [data-ck]").forEach((i) => i.addEventListener("change", () => {
    const c = CK[Number(i.dataset.ck)], box = i.dataset.e ? c[i.dataset.e] : c;
    box[i.dataset.k] = i.value;
    if (i.dataset.k !== "note") renderCircuits();
  }));
  $$("#ck-table [data-ck-del]").forEach((b) => b.addEventListener("click", () => {
    CK.splice(Number(b.dataset.ckDel), 1);
    renderCircuits();
  }));
  $$("#ck-table [data-ck-keep]").forEach((b) => b.addEventListener("click", () => {
    const { num, type, a, z } = CK_VIEW.rows.find((r) => r.num === Number(b.dataset.ckKeep));
    CK.push(ckCopy({ num, type, a, z, note: "" }));
    renderCircuits();
  }));
  $$("#ck-loose [data-ck-loose]").forEach((b) => b.addEventListener("click", () => {
    const l = loose[Number(b.dataset.ckLoose)];
    CK.push({ type: "T1", a: { place: l.place, port: l.port }, z: { place: "", port: "" }, note: "" });
    renderCircuits();
  }));
  $$("#ck-codes [data-ck-code]").forEach((i) => i.addEventListener("change", () => {
    CK_CODES[i.dataset.ckCode] = i.value.trim().toUpperCase();
  }));
}

$("#ck-add").addEventListener("click", () => {
  CK.push({ type: "T1", a: { place: "", port: "" }, z: { place: "", port: "" }, note: "" });
  renderCircuits();
});

// ---------- finding out what is plugged into what ----------
async function ckFind(btn) {
  const panel = $("#ck-found");
  await busy(btn, async () => {
    panel.innerHTML = `<p class="hint">Listening to the keepalives on every T1 that's up. This takes about a minute.</p>`;
    panel.scrollIntoView({ behavior: "smooth", block: "center" });
    try { ckShowFound(await api("/api/circuits/find", { body: {} })); }
    catch (e) { panel.innerHTML = ""; throw e; }
  }).catch(() => {});
}
$("#ck-find").addEventListener("click", (e) => ckFind(e.target));

function ckShowFound(r) {
  const places = ckPlaces();
  const name = (x) => `${esc((places.find((p) => p.place === x.place) || {}).name || x.place)} ${esc(x.port)}`;
  const idOf = (num) => (CK_VIEW.rows.find((x) => x.num === num) || { id: num }).id;
  const fresh = r.found.filter((f) => f.status !== "same"), same = r.found.length - fresh.length;
  $("#ck-found").innerHTML = `<h3>What the T1s say</h3>` +
    fresh.map((f) => `<p>${name(f.a)} &harr; ${name(f.z)}${f.replaces.length
      ? ` <span class="ca-warn">corrects ${f.replaces.map((n) => esc(idOf(n))).join(", ")}</span>` : ""}</p>`).join("") +
    (same ? `<p class="hint">${caPlural(same, "circuit")} in the list confirmed.</p>` : "") +
    r.unsure.map((g) => `<p class="ca-warnline">Can't tell these apart, so check the cables:
      ${g.map(name).join(", ")}</p>`).join("") +
    r.alone.map((x) => `<p class="hint">${name(x)} is up, but the other end isn't a router this app
      reads${x.says ? ` (its dial peer says "${esc(x.says)}")` : ""}.</p>`).join("") +
    r.missed.map((m) => `<p class="ca-warnline">${esc(m)}</p>`).join("") +
    (fresh.length ? `<div class="btn-row"><button class="accent" id="ck-use">Use ${fresh.length === 1 ? "it" : "these"} and check again</button></div>`
      : `<p class="hint">Nothing new. A T1 that's down can't be found this way.</p>`);
  $("#ck-use")?.addEventListener("click", (e) => busy(e.target, async () => {
    for (const f of fresh) {
      const ends = { a: { ...f.a }, z: { ...f.z } };
      const c = CK.find((x) => Number(x.num) === f.replaces[0]);
      for (const n of f.replaces.slice(1)) CK.splice(CK.findIndex((x) => Number(x.num) === n), 1);
      if (c) Object.assign(c, ends);
      else CK.push({ type: "T1", ...ends, note: "" });
    }
    $("#ca-fix").hidden = true;          // worked out without these
    await ckSave();
    renderCaReport(await api("/api/callaudit/run", { body: {} }));
    $("#ca-results").scrollIntoView({ behavior: "smooth", block: "start" });
  }).catch(() => {}));
}

// ---------- the IDs as descriptions on the routers ----------
async function ckLabels() {
  const peers = $("#ck-peers").checked;
  const r = await api("/api/circuits/labels", { body: { preview: true, peers } });
  const todo = r.routers.filter((x) => x.commands.length);
  $("#ck-labels-out").innerHTML = !todo.length
    ? `<p class="hint">${r.routers.some((x) => x.labels) ? "Every label is up to date."
      : "Nothing to label yet. Add circuits and save them first."}</p>`
    : `<p class="hint">These change descriptions only, and keep your own text that's already there. A T1 on no circuit, with nothing up on it, is called spare.</p>` +
      todo.map((x) => `<h3>${esc(x.name)} ${x.live
        ? `<button class="small accent" data-ck-apply="${esc(x.device)}">Send to ${esc(x.name)}</button>`
        : `<span class="hint">didn't answer, so this can't be sent now</span>`}</h3>
      <pre class="mono-block">${esc(x.commands.join("\n"))}</pre>`).join("");
  $$("#ck-labels-out [data-ck-apply]").forEach((b) => b.addEventListener("click", () => busy(b, async () => {
    const a = await api("/api/circuits/labels", { body: { router: b.dataset.ckApply, peers } });
    CK_VIEW = a.circuits;
    renderCircuits();
    toast(a.ok ? "labels are on. Save to NVRAM to keep them after a reboot"
      : `the router refused: ${a.errors.map((e) => e.command).join("; ")}`, !a.ok);
    await ckLabels();
  }).catch(() => {})));
}
$("#ck-labels").addEventListener("click", (e) => busy(e.target, ckLabels).catch(() => {}));

function renderCaSystems() {
  $("#ca-systems tbody").innerHTML = CA_SYS.map((s, n) => `<tr>
    <td><input data-ca-s="${n}" data-k="name" value="${esc(s.name)}" placeholder="Show phone company" style="width:16em"></td>
    <td><input data-ca-s="${n}" data-k="host" value="${esc(s.host || "")}" placeholder="10.1.2.1" style="width:10em"></td>
    <td><input data-ca-s="${n}" data-k="numbers" value="${esc(s.numbers || "")}" placeholder="2000-2199, 411" style="width:20em"></td>
    <td><label class="checkbox"><input type="checkbox" data-ca-s="${n}" data-k="directory" ${s.directory ? "checked" : ""}>
      its ${CA ? CA.directory : 0} numbers</label></td>
    <td><button class="small danger" data-ca-del="${n}">remove</button></td></tr>`).join("") ||
    `<tr><td colspan="5" class="dim">none yet</td></tr>`;
  $$("#ca-systems [data-ca-s]").forEach((i) => i.addEventListener("change", () => {
    CA_SYS[Number(i.dataset.caS)][i.dataset.k] = i.type === "checkbox" ? i.checked : i.value;
    if (i.dataset.k === "name") renderCircuits();
  }));
  $$("#ca-systems [data-ca-del]").forEach((b) => b.addEventListener("click", () => {
    const [gone] = CA_SYS.splice(Number(b.dataset.caDel), 1);
    for (const c of CK) for (const e of ["a", "z"]) if (c[e].place === "sys:" + gone.id) c[e].place = "";
    renderCaSystems();
    renderCircuits();
  }));
}

$("#ca-sys-add").addEventListener("click", () => {
  CA_SYS.push({ id: "s" + Date.now().toString(36), name: "", host: "", numbers: "", directory: false });
  renderCaSystems();
  renderCircuits();
  $("#ca-systems tbody tr:last-child input").focus();
});
async function ckSave() {
  const r = await api("/api/callaudit/config", { body: { circuits: CK, codes: CK_CODES, systems: CA_SYS } });
  ckLoad(r.config, r.circuits);
  $("#ck-labels-out").innerHTML = $("#ck-found").innerHTML = "";
}
$$(".ck-save").forEach((b) => b.addEventListener("click", () => busy(b, async () => {
  await ckSave();
  toast("saved. Check again to use it");
}).catch(() => {})));
