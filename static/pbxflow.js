"use strict";
// ---------- Phone System: ring groups, menus, greetings, voicemail ----------
const PF_EDIT = {};         // what each form is changing: groups, menus, greets, boxes -> number or null
let PF_AUDIO = null;        // the greeting being made: {audio: base64} or {recorded: true}
let PM_OPEN = null;         // mailbox whose messages are shown
const PF_KEYS = [..."123456789*0#"];

// ----- "goes to" -----
function pfName(v) {
  if (!v || v === "hangup") return "hang up";
  if (v === "again") return "hear it again";
  if (v.startsWith("vm:")) return `voicemail ${v.slice(3)}`;
  const x = [...PX.lines, ...PX.groups, ...PX.menus].find((l) => l.ext === v);
  return x ? `${v} ${x.name}` : v;
}
function pfDest(el, v, { none = "", again = false } = {}) {
  const opt = (k, text) => `<option value="${esc(k)}" ${k === v ? "selected" : ""}>${esc(text)}</option>`;
  const part = (name, list) => list.length ? `<optgroup label="${name}">${list.join("")}</optgroup>` : "";
  const nums = (l) => l.map((x) => opt(x.ext, `${x.ext} ${x.name}`));
  const known = !v || ["hangup", "again"].includes(v) || v.startsWith("vm:") || [...PX.lines, ...PX.groups, ...PX.menus].some((x) => x.ext === v);
  el = typeof el === "string" ? $(el) : el;
  el.innerHTML = `<select aria-label="Goes to">${none ? opt("", none) : ""}${opt("hangup", "hang up")}${again ? opt("again", "hear it again") : ""}
    ${part("Voicemail", PX.boxes.map((b) => opt("vm:" + b.box, `voicemail ${b.box} ${b.name}`)))}${part("Lines", nums(PX.lines))}
    ${part("Groups", nums(PX.groups))}${part("Menus", nums(PX.menus))}<option value="other" ${known ? "" : "selected"}>another number…</option></select>
    <input class="mono" placeholder="1000" style="width:6em" aria-label="Number" autocomplete="off" value="${known ? "" : esc(v)}" ${known ? "hidden" : ""}>`;
  const [sel, num] = el.children;
  sel.onchange = () => { num.hidden = sel.value !== "other"; if (!num.hidden) num.focus(); };
}
function pfRead(el) {
  const [sel, num] = (typeof el === "string" ? $(el) : el).children;
  return sel.value === "other" ? num.value.trim() || "?" : sel.value;
}
// 1000,1001,1002,5910 -> 1000-1002, 5910
function pfRanges(list) {
  const out = [];
  for (const n of list) {
    const last = out.at(-1);
    if (last && n.length === last[1].length && Number(n) === Number(last[1]) + 1) last[1] = n;
    else out.push([n, n]);
  }
  return out.map(([a, b]) => a === b ? a : `${a}-${b}`).join(", ");
}

// ----- groups and menus -----
const pfBtns = (what, id) => `<td><button class="small" data-pf="edit" data-what="${what}" data-id="${esc(id)}">Edit</button>
  <button class="small danger" data-pf="del" data-what="${what}" data-id="${esc(id)}">Remove</button></td>`;
const pfRows = (sel, rows, cols, none) => { $(sel + " tbody").innerHTML = rows.join("") || `<tr><td colspan="${cols}" class="hint">${none}</td></tr>`; };

async function loadPbxFlow() {
  await pxRead();
  pfRows("#pf-groups", PX.groups.map((g) => `<tr><td class="mono">${esc(g.ext)}</td><td>${esc(g.name)}</td><td class="mono">${esc(pfRanges(g.members))}</td>
    <td>${g.turns ? "one after another" : "all at once"}, ${g.secs} s${g.turns ? " each" : ""}${g.music ? ", music" : ""}</td><td>${esc(pfName(g.then))}</td>${pfBtns("groups", g.ext)}</tr>`), 6, "no groups yet");
  const greet = (id) => PX.greetings.find((g) => g.id === id)?.name || "a beep";
  pfRows("#pf-menus", PX.menus.map((m) => `<tr><td class="mono">${esc(m.ext)}</td><td>${esc(m.name)}</td><td>${esc(greet(m.greeting))}</td>
    <td>${PF_KEYS.filter((k) => m.keys[k]).map((k) => `<b>${k}</b> ${esc(pfName(m.keys[k]))}`).concat(m.dial ? ["any extension"] : []).join("<br>") || "none"}</td>
    <td>${m.wait ? `after ${m.wait} s: ` : ""}${esc(pfName(m.then))}</td>${pfBtns("menus", m.ext)}</tr>`), 6, "no menus yet");
  pfRows("#pf-greets", PX.greetings.map((g) => `<tr><td>${esc(g.name)}</td><td>${esc(g.text)}</td><td>${g.secs ? `${Math.round(g.secs)} s` : "missing"}</td>
    <td><button class="small" data-pf="play" data-id="${esc(g.id)}">Play</button> ${pfBtns("greets", g.id).slice(4)}</tr>`), 4, "no greetings yet");
}

function pfGroupForm(g) {
  PF_EDIT.groups = g?.ext || null;
  $("#pf-g-form").hidden = false;
  $("#pf-g-ext").value = g?.ext || "";
  $("#pf-g-name").value = g?.name || "";
  $("#pf-g-members").value = pfRanges(g?.members || []);
  $("#pf-g-turns").value = g?.turns ? "1" : "";
  $("#pf-g-music").value = g?.music ? "1" : "";
  $("#pf-g-secs").value = g?.secs || 25;
  pfDest("#pf-g-then", g?.then || "hangup");
  $("#pf-g-ext").focus();
}
function pfMenuForm(m) {
  PF_EDIT.menus = m?.ext || null;
  $("#pf-m-form").hidden = false;
  $("#pf-m-ext").value = m?.ext || "";
  $("#pf-m-name").value = m?.name || "";
  $("#pf-m-greeting").innerHTML = `<option value="">a beep</option>` + PX.greetings.map((g) => `<option value="${esc(g.id)}">${esc(g.name)}</option>`).join("");
  $("#pf-m-greeting").value = m?.greeting || "";
  $("#pf-m-dial").checked = !!m?.dial;
  $("#pf-m-wait").value = m?.wait ?? 5;
  $("#pf-m-keys").innerHTML = PF_KEYS.map((k) => `<div><b class="mono">${k}</b> <span data-key="${k}"></span></div>`).join("");
  $$("#pf-m-keys [data-key]").forEach((el) => pfDest(el, m?.keys[el.dataset.key] || "", { none: "nothing", again: true }));
  pfDest("#pf-m-then", m?.then || "hangup", { again: true });
  $("#pf-m-ext").focus();
}
async function pfSave(btn, what, item, form) {
  const r = await busy(btn, () => api("/api/pbx/" + what, { body: { old: PF_EDIT[what], item } })).catch(() => null);
  if (!r) return;
  toast(`${item.ext} is saved, and in use`);
  $(form).hidden = true;
  await loadPbxFlow();
}
$("#pf-g-new").addEventListener("click", () => pfGroupForm());
$("#pf-m-new").addEventListener("click", () => pfMenuForm());
$("#pf-g-cancel").addEventListener("click", () => { $("#pf-g-form").hidden = true; });
$("#pf-m-cancel").addEventListener("click", () => { $("#pf-m-form").hidden = true; });
$("#pf-g-save").addEventListener("click", (e) => pfSave(e.target, "groups", {
  ext: $("#pf-g-ext").value.trim(), name: $("#pf-g-name").value, members: $("#pf-g-members").value, turns: !!$("#pf-g-turns").value,
  music: !!$("#pf-g-music").value, secs: $("#pf-g-secs").value, then: pfRead("#pf-g-then") }, "#pf-g-form"));
$("#pf-m-save").addEventListener("click", (e) => {
  const keys = {};
  $$("#pf-m-keys [data-key]").forEach((el) => { const v = pfRead(el); if (v) keys[el.dataset.key] = v; });
  pfSave(e.target, "menus", { ext: $("#pf-m-ext").value.trim(), name: $("#pf-m-name").value, greeting: $("#pf-m-greeting").value, keys,
    dial: $("#pf-m-dial").checked, wait: $("#pf-m-wait").value, then: pfRead("#pf-m-then") }, "#pf-m-form");
});
$("#tab-pbxflow").addEventListener("click", async (e) => {
  const { pf, what, id } = e.target.dataset || {};
  if (!pf) return;
  if (pf === "play") return new Audio(`/api/pbx/greetings/${encodeURIComponent(id)}?${Date.now()}`).play().catch((x) => toast(x.message, true));
  const x = { groups: PX.groups, menus: PX.menus, greets: PX.greetings }[what].find((i) => (i.ext || i.id) === id);
  if (pf === "edit") return { groups: pfGroupForm, menus: pfMenuForm, greets: pfGreetForm }[what](x);
  if (!confirm(`Remove ${x.name}${x.ext ? ` (${x.ext})` : ""}?`)) return;
  const r = await busy(e.target, () => what === "greets" ? api("/api/pbx/greetings", { method: "DELETE", body: { id } })
    : api("/api/pbx/" + what, { method: "DELETE", body: { which: id } })).catch(() => null);
  if (!r) return;
  $({ groups: "#pf-g-form", menus: "#pf-m-form", greets: "#pf-s-form" }[what]).hidden = true;
  await loadPbxFlow();
});

// ----- greetings -----
// Any sound the browser can read -> mono 16-bit WAV at a sensible level: 8 kHz is what a call needs.
async function pfWav(buf, rate = 8000) {
  const a = await new OfflineAudioContext(1, 1, rate).decodeAudioData(buf);
  const n = a.length, mix = new Float32Array(n);
  for (let c = 0; c < a.numberOfChannels; c++) a.getChannelData(c).forEach((v, i) => { mix[i] += v; });
  let top = 0;
  for (const v of mix) top = Math.max(top, Math.abs(v));
  const gain = top ? 0.7 / top : 0, out = new DataView(new ArrayBuffer(44 + n * 2));
  const put = (at, s) => [...s].forEach((ch, i) => out.setUint8(at + i, ch.charCodeAt(0)));
  put(0, "RIFF"); out.setUint32(4, 36 + n * 2, true); put(8, "WAVEfmt "); out.setUint32(16, 16, true);
  out.setUint16(20, 1, true); out.setUint16(22, 1, true); out.setUint32(24, rate, true); out.setUint32(28, rate * 2, true);
  out.setUint16(32, 2, true); out.setUint16(34, 16, true); put(36, "data"); out.setUint32(40, n * 2, true);
  mix.forEach((v, i) => out.setInt16(44 + i * 2, Math.round(v * gain * 32767), true));
  return new Blob([out], { type: "audio/wav" });
}
const pfB64 = (blob) => new Promise((ok, no) => {
  const r = new FileReader();
  r.onload = () => ok(r.result.split(",")[1]);
  r.onerror = () => no(r.error);
  r.readAsDataURL(blob);
});
function pfHear(url) {
  const a = $("#pf-s-play");
  if (a.src.startsWith("blob:")) URL.revokeObjectURL(a.src);
  a.hidden = !url;
  if (url) a.src = url; else a.removeAttribute("src");
}
async function pfTake(buf, text = "") {
  const wav = await pfWav(buf).catch(() => { throw new Error("this browser can't read that sound file"); });
  PF_AUDIO = { audio: await pfB64(wav), text };
  pfHear(URL.createObjectURL(wav));
}
function pfHow() { $$("#pf-s-form [data-how]").forEach((x) => { x.hidden = x.dataset.how !== $("#pf-s-how").value; }); }
function pfGreetForm(g) {
  PF_EDIT.greets = g?.id || null;
  PF_AUDIO = null;
  $("#pf-s-form").hidden = false;
  $("#pf-s-name").value = g?.name || "";
  $("#pf-s-text").value = g?.text || "";
  $("#pf-s-file").value = "";
  $("#pf-s-how option[value=say]").disabled = !PX.speaks;
  $("#pf-s-how").value = PX.speaks ? "say" : "phone";
  pfHow();
  pfHear(g ? `/api/pbx/greetings/${encodeURIComponent(g.id)}?${Date.now()}` : "");
  $("#pf-s-name").focus();
}
const pfSay = (btn) => busy(btn, async () => {
  const text = $("#pf-s-text").value.trim();
  const r = await fetch("/api/pbx/say", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }) });
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || "the voice didn't answer");
  await pfTake(await r.arrayBuffer(), text);
});
$("#pf-s-new").addEventListener("click", () => pfGreetForm());
$("#pf-s-cancel").addEventListener("click", () => { $("#pf-s-form").hidden = true; pfHear(""); });
$("#pf-s-how").addEventListener("change", pfHow);
$("#pf-s-say").addEventListener("click", (e) => pfSay(e.target).then(() => $("#pf-s-play").play()).catch(() => {}));
$("#pf-s-file").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (f) await pfTake(await f.arrayBuffer()).catch((x) => toast(x.message, true));
});
$("#pf-s-ring").addEventListener("click", async (e) => {
  const say = $("#pf-s-ringing");
  await busy(e.target, async () => {
    let r = await api("/api/pbx/record", { body: { number: $("#pf-s-num").value.trim() } });
    PF_AUDIO = null;
    pfHear("");
    say.textContent = "ringing…";
    for (let i = 0; i < 300; i++) {
      await new Promise((ok) => setTimeout(ok, 1500));
      r = await api("/api/pbx/record");
      say.textContent = r.busy ? r.state + "…" : r.state === "done" ? "Recorded. Listen below, then save it." : "Nothing was recorded.";
      if (!r.busy) break;
    }
    if (r.state !== "done") return;
    PF_AUDIO = { recorded: true };
    pfHear("/api/pbx/greetings/recording?" + Date.now());
  }).catch(() => {});
});
$("#pf-s-save").addEventListener("click", async (e) => {
  const old = PX.greetings.find((g) => g.id === PF_EDIT.greets);
  const typed = $("#pf-s-text").value.trim();
  // typed something new and went straight to Save: make the sound first
  if ($("#pf-s-how").value === "say" && typed && typed !== (PF_AUDIO?.text ?? old?.text)) {
    try { await pfSay(e.target); } catch { return; }
  }
  const r = await busy(e.target, () => api("/api/pbx/greetings", { body: { id: PF_EDIT.greets, name: $("#pf-s-name").value, ...PF_AUDIO } })).catch(() => null);
  if (!r) return;
  toast("the greeting is saved");
  $("#pf-s-form").hidden = true;
  pfHear("");
  await loadPbxFlow();
});

// ----- voicemail -----
async function loadPbxMail() {
  await pxRead();
  const from = (n) => [...PX.lines, ...PX.groups, ...PX.menus].filter((x) => x.then === "vm:" + n || Object.values(x.keys || {}).includes("vm:" + n)).map((x) => x.ext);
  pfRows("#pm-boxes", PX.boxes.map((b) => `<tr><td class="mono">${esc(b.box)}</td><td>${esc(b.name)}</td><td>${b.new ? `<b>${b.new}</b>` : 0}</td><td>${b.old}</td>
    <td class="mono">${esc(pfRanges(from(b.box))) || "nothing yet"}</td><td><button class="small" data-pm="open" data-id="${esc(b.box)}">Messages</button>
    <button class="small" data-pm="edit" data-id="${esc(b.box)}">Edit</button> <button class="small danger" data-pm="del" data-id="${esc(b.box)}">Remove</button></td></tr>`), 6, "no mailboxes yet");
  const check = PX.lines.find((l) => l.kind === "check" && !l.off);
  $("#pm-check").textContent = check ? `Dial ${check.ext} to listen from a phone, or to record your own announcement.` : `To listen from a phone, add a line of the kind "${PX.kinds.check}".`;
  if (PM_OPEN && !PX.boxes.some((b) => b.box === PM_OPEN)) PM_OPEN = null;
  $("#pm-panel").hidden = !PM_OPEN;
  if (PM_OPEN) await pmMessages();
}
async function pmMessages() {
  const box = PM_OPEN, url = (m) => `/api/pbx/boxes/${encodeURIComponent(box)}/messages/${encodeURIComponent(m.id)}`;
  const { messages } = await api(`/api/pbx/boxes/${encodeURIComponent(box)}/messages`);
  if (box !== PM_OPEN) return;
  $("#pm-who").textContent = `${box} ${PX.boxes.find((b) => b.box === box)?.name || ""}`;
  pfRows("#pm-msgs", messages.map((m) => `<tr data-id="${esc(m.id)}"><td>${m.new ? "<b>new</b>" : ""}</td><td>${esc(m.from)}</td><td>${esc(new Date(m.t * 1000).toLocaleString())}</td>
    <td>${pxSecs(m.secs)}</td><td><audio controls preload="none" src="${esc(url(m))}"></audio></td><td><button class="small danger" data-pm="drop" data-id="${esc(m.id)}">Delete</button></td></tr>`), 6, "no messages");
}
function pmForm(b) {
  PF_EDIT.boxes = b?.box || null;
  $("#pm-box").value = b?.box || "";
  $("#pm-name").value = b?.name || "";
  $("#pm-pin").value = "";
  $("#pm-pin").placeholder = b ? "empty = keep it" : "4 to 10 digits";
  $("#pm-catch-l").hidden = !!b;
  $("#pm-save").textContent = b ? "Save" : "Add";
  $("#pm-cancel").hidden = !b;
}
pmForm();
$("#pm-cancel").addEventListener("click", () => pmForm());
$("#pm-save").addEventListener("click", async (e) => {
  const old = PF_EDIT.boxes, item = { box: $("#pm-box").value.trim(), name: $("#pm-name").value, pin: $("#pm-pin").value.trim(), catch: !old && $("#pm-catch").checked };
  const r = await busy(e.target, () => api("/api/pbx/boxes", { body: { old, item, zone: Intl.DateTimeFormat().resolvedOptions().timeZone } })).catch(() => null);
  if (!r) return;
  toast(`mailbox ${item.box} is saved`);
  if (PM_OPEN === old) PM_OPEN = item.box;
  pmForm();
  await loadPbxMail();
});
$("#tab-pbxmail").addEventListener("click", async (e) => {
  const { pm, id } = e.target.dataset || {};
  if (!pm) return;
  const b = PX.boxes.find((x) => x.box === id);
  if (pm === "open") { PM_OPEN = id; return busy(e.target, loadPbxMail).catch(() => {}); }
  if (pm === "edit") return pmForm(b);
  const n = pm === "del" ? b.new + b.old : 0;
  if (!confirm(pm === "drop" ? "Delete this message?" : `Remove mailbox ${id}${n ? ` and its ${n} message${n === 1 ? "" : "s"}` : ""}?`)) return;
  const r = await busy(e.target, () => pm === "drop" ? api(`/api/pbx/boxes/${encodeURIComponent(PM_OPEN)}/messages/${encodeURIComponent(id)}`, { method: "DELETE" })
    : api("/api/pbx/boxes", { method: "DELETE", body: { which: id } })).catch(() => null);
  if (!r) return;
  if (id === PF_EDIT.boxes) pmForm();
  await loadPbxMail();
});
// heard to the end: no longer new, and the lamp on the phone goes out
$("#pm-msgs").addEventListener("ended", async (e) => {
  const row = e.target.closest("tr"), box = PM_OPEN;
  if (!row.querySelector("b")) return;
  try { await api(`/api/pbx/boxes/${encodeURIComponent(box)}/messages/${encodeURIComponent(row.dataset.id)}`, { method: "POST", body: {} }); } catch { return; }
  await loadPbxMail();
}, true);
