"use strict";
// ---------- Phone System: Asterisk on this server ----------
let PX = null;              // what /api/pbx said last
let PX_EDIT = null;         // number of the line in the form, or null when adding
let PX_REACH = {};          // router id -> what it does with our lines
let PX_ROUTES = [], PX_TRUNKS = [];      // what the tables show, saved or not
const PX_DIRTY = { routes: false, trunks: false, nets: false };

const pxSecs = (s) => s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min` : s >= 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${s} s`;
const pxDot = (ok, text) => `<span style="color:var(--${ok ? "green" : "red"})">${esc(text)}</span>`;
const pxSeen = (x) => !x ? pxDot(false, "not answering") : x.up ? pxDot(true, `online${x.ms ? `, ${Math.round(x.ms)} ms` : ""}`) : x.state === "NonQual" ? "checking…" : pxDot(false, "not answering");

async function pxRead() {
  const d = PX = await api("/api/pbx");
  $("#px-state").textContent = d.running ? "running" : "not running";
  $("#px-state").className = "tc-pill " + (d.running ? "good" : "bad");
  const on = d.lines.filter((l) => l.kind === "phone" && l.seen?.up).length, phones = d.lines.filter((l) => l.kind === "phone").length;
  $("#px-sum").textContent = d.error || `${d.lines.length} line${d.lines.length === 1 ? "" : "s"}, ${phones ? `${on} of ${phones} phones online, ` : ""}up for ${pxSecs(d.up || 0)}`;
  $("#px-911").hidden = d.emergency || !phones;
  return d;
}

// ----- lines -----
function pxReachCell(l) {
  if (l.off) return "";
  const known = PX.trunks.filter((t) => PX_REACH[t.id]?.lines);
  return known.map((t) => {
    const why = PX_REACH[t.id].lines[l.ext];
    return why ? `<span title="${esc(why)}">${pxDot(false, `not from ${t.name}`)}</span>` : pxDot(true, t.name);
  }).join("<br>");
}

function pxDrawLines() {
  const picked = new Set($$("#px-lines tbody input:checked").map((i) => i.value));
  $("#px-lines tbody").innerHTML = PX.lines.map((l) => `<tr><td><input type="checkbox" value="${esc(l.ext)}" ${picked.has(l.ext) ? "checked" : ""} aria-label="Select ${esc(l.ext)}"></td>
    <td class="mono">${esc(l.ext)}</td><td>${esc(l.name)}</td><td>${esc(PX.kinds[l.kind])}</td>
    <td>${l.off ? "switched off" : l.kind !== "phone" ? "" : l.seen ? `${pxSeen(l.seen)} <span class="hint">${esc(l.seen.address)}</span>` : "not registered"}</td>
    <td>${pxReachCell(l)}</td><td>${esc(l.note)}</td>
    <td>${l.kind === "phone" ? `<button class="small" data-px="show" data-ext="${esc(l.ext)}">Password</button> ` : ""}<button class="small" data-px="edit" data-ext="${esc(l.ext)}">Edit</button>
      <button class="small" data-px="${l.off ? "on" : "off"}" data-ext="${esc(l.ext)}">Switch ${l.off ? "on" : "off"}</button></td></tr>`).join("")
    || `<tr><td colspan="8" class="hint">no lines yet</td></tr>`;
  pxPicked();
  $("#px-calls tbody").innerHTML = PX.calls.map((c) => `<tr><td>${esc(c.who)}</td><td class="mono">${esc(c.caller)}</td><td class="mono">${esc(c.dialed)}</td>
    <td>${esc(c.state === "Up" ? "talking" : c.state.toLowerCase())}</td><td>${pxSecs(c.secs)}</td></tr>`).join("") || `<tr><td colspan="5" class="hint">none</td></tr>`;
}

function pxPicked() {
  const all = $$("#px-lines tbody input"), n = all.filter((i) => i.checked).length;
  $("#px-del").disabled = !n;
  $("#px-del").textContent = n ? `Remove ${n}` : "Remove";
  $("#px-all").checked = n > 0 && n === all.length;
}

async function loadPbxLines() {
  await pxRead();
  const kind = $("#px-kind").value || "phone";
  $("#px-kind").innerHTML = Object.entries(PX.kinds).map(([k, v]) => `<option value="${k}">${esc(v)}</option>`).join("");
  $("#px-kind").value = kind;
  if (!PX_EDIT && !$("#px-num").value) pxForm();
  pxDrawLines();
  await pxReach();
}

// what each router does with our numbers; reads its config, so it comes after the table
async function pxReach() {
  await Promise.all(PX.trunks.filter((t) => t.device).map(async (t) => {
    try { PX_REACH[t.id] = await api("/api/pbx/reach?trunk=" + encodeURIComponent(t.id)); }
    catch (e) { PX_REACH[t.id] = { error: e.message }; }
  }));
  pxDrawLines();
  $("#px-reach").innerHTML = PX.trunks.map((t) => {
    const r = PX_REACH[t.id];
    if (!r) return "";
    if (r.error) return `<p class="hint">${esc(t.name)} can't be read: ${esc(r.error)}</p>`;
    const stuck = Object.keys(r.stuck).length;
    return (r.commands.length ? `<p><button class="accent small" data-px="teach" data-ext="${esc(t.id)}">Update ${esc(t.name)}</button>
        <span class="hint">so its dial peers send these numbers here</span></p>` : "") +
      (stuck ? `<p class="hint">${esc(t.name)} uses ${esc(Object.keys(r.stuck).join(", "))} itself. Pick other numbers, or remove the dial peer there first.</p>` : "");
  }).join("");
}

// Passwords are dots until Show, and dots again after half a minute.
let PX_HIDE = 0;
function pxTell(phones) {
  const draw = (on) => {
    clearTimeout(PX_HIDE);
    $("#px-told").textContent = !phones?.length ? "" : `Set the phone's SIP server to ${PX.server}, port 5060, UDP.\n\n` + phones.map((p) => `${p.ext.padEnd(8)}password: ${on ? p.password : "••••••••"}   ${p.name}`).join("\n");
    $("#px-told-show").textContent = on ? "Hide" : "Show";
    $("#px-told-show").onclick = () => draw(!on);
    if (on) PX_HIDE = setTimeout(draw, 30000, false);
  };
  $("#px-told").hidden = $("#px-told-btns").hidden = !phones?.length;
  draw(false);
  if (phones?.length) $("#px-told").scrollIntoView({ block: "nearest" });
}
$("#px-told-close").addEventListener("click", () => pxTell());

function pxForm(l) {
  PX_EDIT = l ? l.ext : null;
  $("#px-num-l").textContent = l ? "Number" : "Numbers";
  $("#px-num").value = l?.ext || "";
  $("#px-name").value = l?.name || "";
  $("#px-kind").value = l?.kind || "phone";
  $("#px-note").value = l?.note || "";
  $("#px-pw").value = "";
  $("#px-pw").placeholder = l ? "empty = keep it" : "empty = made up";
  $("#px-add").textContent = l ? "Save" : "Add";
  $("#px-cancel").hidden = !l;
  $("#px-secs").value = l?.secs || 25;
  pfDest("#px-then", l?.then || "hangup");
  pxPhoneOnly();
  if (l) $("#px-num").focus();
}
const pxPhoneOnly = () => $$("#px-form [data-phone]").forEach((x) => { x.hidden = $("#px-kind").value !== "phone"; });
$("#px-kind").addEventListener("change", pxPhoneOnly);
$("#px-cancel").addEventListener("click", () => pxForm());
$("#px-add").addEventListener("click", async (e) => {
  const f = { name: $("#px-name").value, kind: $("#px-kind").value, note: $("#px-note").value };
  if (f.kind === "phone") Object.assign(f, { password: $("#px-pw").value, secs: $("#px-secs").value, then: pfRead("#px-then") });
  const num = $("#px-num").value.trim(), typed = f.password;
  const body = PX_EDIT ? { ...f, ext: PX_EDIT, new_ext: num } : { ...f, numbers: num };
  const r = await busy(e.target, () => api("/api/pbx/lines", { body })).catch(() => null);
  if (!r) return;
  toast(PX_EDIT ? `${num} is saved` : `${r.added} line${r.added === 1 ? "" : "s"} added`);
  if (!typed) pxTell(r.phones);
  pxForm();
  await loadPbxLines();
});
$("#px-refresh").addEventListener("click", (e) => busy(e.target, loadPbxLines).catch(() => {}));
$("#px-all").addEventListener("change", (e) => { $$("#px-lines tbody input").forEach((i) => { i.checked = e.target.checked; }); pxPicked(); });
$("#px-lines").addEventListener("change", (e) => { if (e.target.closest("tbody")) pxPicked(); });
$("#px-del").addEventListener("click", async (e) => {
  const exts = $$("#px-lines tbody input:checked").map((i) => i.value);
  if (!confirm(`Remove ${exts.length === 1 ? "line " + exts[0] : exts.length + " lines: " + exts.join(", ")}?`)) return;
  const r = await busy(e.target, () => api("/api/pbx/lines", { method: "DELETE", body: { exts } })).catch(() => null);
  if (!r) return;
  if (exts.includes(PX_EDIT)) pxForm();
  await loadPbxLines();
});
$("#tab-pbxlines").addEventListener("click", async (e) => {
  const what = e.target.dataset?.px, ext = e.target.dataset?.ext;
  if (!what) return;
  const run = (f) => busy(e.target, f).catch(() => null);
  if (what === "edit") return pxForm(PX.lines.find((l) => l.ext === ext));
  if (what === "show") {
    const r = await run(() => api(`/api/pbx/lines/${encodeURIComponent(ext)}/password`));
    if (r) pxTell(r.phones);
    return;
  }
  if (what === "teach") return pxTeach(e.target, ext);
  if (await run(() => api("/api/pbx/lines", { body: { ext, off: what === "off" } }))) await loadPbxLines();
});

async function pxTeach(btn, trunk) {
  const name = PX.trunks.find((t) => t.id === trunk).name;
  const go = (body) => busy(btn, () => api("/api/pbx/reach", { body: { trunk, ...body } })).catch(() => null);
  const p = await go({ preview: true });
  if (!p) return;
  if (!p.commands.length) { toast(`${name} is up to date`); return pxReach(); }
  if (!confirm(`Send this to ${name}, and save its configuration?\n\n${p.commands.join("\n")}`)) return;
  const r = await go({ commands: p.commands, save: true });
  if (!r) return;
  toast(!r.ok ? `${name} refused: ${r.errors.map((x) => x.command).join(", ")}` : r.saved ? `${name} is updated and saved` : `${name} is updated but NOT saved`, !r.ok || !r.saved);
  await pxReach();
}

// ----- dial patterns -----
async function loadPbxRoutes() {
  const d = await pxRead();
  if (!PX_DIRTY.routes) PX_ROUTES = d.routes.map((r) => ({ ...r }));
  if (!PX_DIRTY.trunks) PX_TRUNKS = d.trunks.map((t) => ({ ...t }));
  if (!PX_DIRTY.nets) $("#px-nets").value = d.networks.join("\n");
  const from = $("#px-from").value;
  $("#px-from").innerHTML = `<option value="phones">a phone here</option>` + d.trunks.map((t) => `<option value="${esc(t.id)}">${esc(t.name)}</option>`).join("");
  if (from) $("#px-from").value = from;
  pxDrawRoutes();
  pxDrawTrunks();
}
const pxMark = (what, on) => { PX_DIRTY[what] = on; $({ routes: "#px-r-save", trunks: "#px-t-save", nets: "#px-n-save" }[what]).disabled = !on; };

function pxDrawRoutes() {
  $("#px-routes tbody").innerHTML = PX_ROUTES.map((r, i) => `<tr data-i="${i}">
    <td><input data-f="pattern" class="mono" value="${esc(r.pattern)}" style="width:9em" aria-label="Pattern"></td>
    <td><select data-f="to" aria-label="Goes to">${PX.trunks.map((t) => `<option value="${esc(t.id)}" ${t.id === r.to ? "selected" : ""}>${esc(t.name)}</option>`).join("")}</select></td>
    <td><input data-f="strip" type="number" min="0" max="15" value="${r.strip || 0}" style="width:4em" aria-label="Digits to drop"></td>
    <td><input data-f="add" value="${esc(r.add)}" style="width:6em" aria-label="Digits to put in front"></td>
    <td><input data-f="note" value="${esc(r.note)}" style="width:14em" aria-label="Note"></td>
    <td><button class="small danger" data-del="${i}">Remove</button></td></tr>`).join("") || `<tr><td colspan="6" class="hint">no patterns yet</td></tr>`;
}
function pxDrawTrunks() {
  $("#px-trunks tbody").innerHTML = PX_TRUNKS.map((t, i) => `<tr data-i="${i}">
    <td><input data-f="name" value="${esc(t.name)}" style="width:12em" aria-label="Name"></td>
    <td><input data-f="host" class="mono" value="${esc(t.host)}" style="width:10em" aria-label="Address"></td>
    <td><select data-f="device" aria-label="Device"><option value="">none</option>${PX.devices.map((d) => `<option value="${esc(d.id)}" ${d.id === t.device ? "selected" : ""}>${esc(d.name)}</option>`).join("")}</select></td>
    <td>${t.id ? pxSeen(t.seen) : ""}</td><td><button class="small danger" data-del="${i}">Remove</button></td></tr>`).join("") || `<tr><td colspan="5" class="hint">no routers yet</td></tr>`;
}
function pxTable(sel, list, what, draw) {
  $(sel).addEventListener("input", (e) => {
    const f = e.target.dataset?.f, row = e.target.closest("tr")?.dataset.i;
    if (!f) return;
    list()[row][f] = f === "strip" ? Number(e.target.value) : e.target.value;
    pxMark(what, true);
  });
  $(sel).addEventListener("click", (e) => {
    const i = e.target.dataset?.del;
    if (i === undefined) return;
    list().splice(i, 1);
    pxMark(what, true);
    draw();
  });
}
pxTable("#px-routes", () => PX_ROUTES, "routes", pxDrawRoutes);
pxTable("#px-trunks", () => PX_TRUNKS, "trunks", pxDrawTrunks);
$("#px-r-add").addEventListener("click", () => {
  if (!PX.trunks.length) return toast("add a router first", true);
  PX_ROUTES.push({ pattern: "", to: PX.trunks[0].id, strip: 0, add: "", note: "" });
  pxMark("routes", true);
  pxDrawRoutes();
  $("#px-routes tbody tr:last-child input").focus();
});
$("#px-t-add").addEventListener("click", () => {
  PX_TRUNKS.push({ name: "", host: "", device: "" });
  pxMark("trunks", true);
  pxDrawTrunks();
  $("#px-trunks tbody tr:last-child input").focus();
});
$("#px-nets").addEventListener("input", () => pxMark("nets", true));
async function pxSave(btn, what, body) {
  const r = await busy(btn, () => api("/api/pbx/setup", { body })).catch(() => null);
  if (!r) return pxMark(what, true);
  pxMark(what, false);
  toast("saved, and in use");
  await loadPbxRoutes();
}
$("#px-r-save").addEventListener("click", (e) => pxSave(e.target, "routes", { routes: PX_ROUTES }));
$("#px-t-save").addEventListener("click", (e) => pxSave(e.target, "trunks", { trunks: PX_TRUNKS.map(({ seen, ...t }) => t) }));
$("#px-n-save").addEventListener("click", (e) => pxSave(e.target, "nets", { networks: $("#px-nets").value.split(/[\s,]+/).filter(Boolean) }));

async function pxTry() {
  const q = new URLSearchParams({ number: $("#px-try").value, from: $("#px-from").value });
  const r = await busy($("#px-try-btn"), () => api("/api/pbx/where?" + q)).catch(() => null);
  if (!r) return;
  $("#px-try-out").textContent = ["line", "group", "menu"].includes(r.to) ? `${r.number} is ${r.name} (${r.kind})`
    : r.to === "router" ? `${r.number} matches ${r.pattern} and goes to ${r.name}${r.sends === r.number ? "" : ` as ${r.sends}`}`
      : `${r.number} goes nowhere`;
}
$("#px-try-btn").addEventListener("click", pxTry);
$("#px-try").addEventListener("keydown", (e) => { if (e.key === "Enter") pxTry(); });

setInterval(() => {         // who is online and which calls are up, while someone looks
  if (document.hidden || deviceRole() !== "pbx" || activeTab() !== "pbxlines") return;
  pxRead().then(pxDrawLines).catch(() => {});
}, 10000);
