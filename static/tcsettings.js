"use strict";
// ---------- Total Control: every setting of the chassis ----------
// Pages come from /api/tc/settings. Edits collect in TCS.edits until Apply.
const TCS = { pages: [], page: null, part: "", data: null, other: null, edits: {}, seq: 0 };
const tcsPage = () => TCS.pages.find((p) => p.id === TCS.page);
const tcsRows = (d) => (d?.groups || []).flatMap((g) => g.settings);

async function loadTcSettings(fresh) {
  if (TCS.device !== DEVICE) Object.assign(TCS, { device: DEVICE, pages: [], edits: {} });
  if (Object.keys(TCS.edits).length) return;     // back from another tab: keep what was typed
  if (!TCS.pages.length || fresh) $("#tcs-body").innerHTML = `<p class="hint">asking the chassis what is in it…</p>`;
  const d = await api("/api/tc/settings" + (fresh ? "?fresh=1" : ""));
  TCS.pages = d.pages;
  $("#tcs-err").hidden = !d.error;
  $("#tcs-err").textContent = d.error || "";
  const group = (kind, label) => {
    const p = d.pages.filter((x) => x.kind === kind);
    return p.length ? `<optgroup label="${label}">${p.map((x) => `<option value="${x.id}">${esc(x.title)}</option>`).join("")}</optgroup>` : "";
  };
  $("#tcs-page").innerHTML = group("card", "Cards") + group("arc", "HiPer ARC (dial-in router)") + group("list", "HiPer ARC lists");
  if (!d.pages.some((p) => p.id === TCS.page)) TCS.page = d.pages[0]?.id || null;
  if (!TCS.page) return;
  $("#tcs-page").value = TCS.page;
  tcsParts();
  await tcsLoad();
}

function tcsParts() {
  const p = tcsPage();
  if (!p.parts.some(([id]) => id === TCS.part)) TCS.part = p.parts[0]?.[0] ?? "";
  $("#tcs-part").innerHTML = p.parts.map(([id, name]) => `<option value="${esc(id)}">${esc(name)}</option>`).join("");
  $("#tcs-part").value = TCS.part;
  $("#tcs-part-label").hidden = p.parts.length < 2;
  const others = p.parts.filter(([id]) => id !== TCS.part);
  $("#tcs-with").innerHTML = `<option value="">nothing</option>` +
    (p.kind === "card" ? `<option value="factory">factory defaults</option>` : "") +
    others.map(([id, name]) => `<option value="=${esc(id)}">${esc(name)}</option>`).join("");
  $("#tcs-with-label").hidden = p.kind === "list" || $("#tcs-with").options.length < 2;
  $("#tcs-find-label").hidden = p.kind === "list";
}

async function tcsLoad() {
  const seq = ++TCS.seq, p = tcsPage();
  TCS.data = TCS.other = null;
  TCS.edits = {};
  if (!p.parts.length) { $("#tcs-body").innerHTML = `<p class="hint">nothing here</p>`; tcsBar(); return; }
  $("#tcs-body").innerHTML = `<p class="hint">reading from the chassis…</p>`;
  tcsBar();
  let d;
  try { d = await api(`/api/tc/settings?page=${p.id}&inst=${encodeURIComponent(TCS.part)}`); }
  catch (e) {
    if (seq === TCS.seq) $("#tcs-body").innerHTML = `<p class="hint">${esc(e.message)}</p>`;
    return;
  }
  if (seq !== TCS.seq) return;                  // another page was picked meanwhile
  TCS.data = d;
  await tcsCompare();
}

async function tcsCompare() {
  const seq = TCS.seq, w = $("#tcs-with").value;
  TCS.other = null;
  if (w === "factory") {
    TCS.other = Object.fromEntries(tcsRows(TCS.data).filter((s) => s.default !== undefined).map((s) => [s.id, s.default]));
  } else if (w) {
    $("#tcs-note").textContent = "reading the other one…";
    const d = await api(`/api/tc/settings?page=${TCS.page}&inst=${encodeURIComponent(w.slice(1))}`);
    if (seq !== TCS.seq) return;
    TCS.other = Object.fromEntries(tcsRows(d).map((s) => [s.id, s.value]));
  }
  tcsRender();
}

const tcsText = (s, v) => {
  if (s.type === "enum") return s.choices.find((c) => String(c[0]) === String(v))?.[1] ?? String(v);
  return s.type === "secret" ? "hidden" : String(v);
};
const tcsCan = (s) => !s.ro && ["enum", "int", "text", "ip", "net", "secret"].includes(s.type);
const tcsDiffers = (s) => TCS.other && s.id in TCS.other && String(TCS.other[s.id]) !== String(s.value);

function tcsInput(s, key, v) {
  const a = `data-tcs="${esc(key)}" aria-label="${esc(s.name)}"`;
  if (s.type === "enum") {
    const known = s.choices.some((c) => String(c[0]) === String(v));
    return `<select ${a}>${known ? "" : `<option value="${esc(v ?? "")}" selected>${esc(v || "?")}</option>`}${
      s.choices.map((c) => `<option value="${esc(c[0])}" ${String(c[0]) === String(v) ? "selected" : ""}>${esc(c[1])}</option>`).join("")}</select>`;
  }
  if (s.type === "int") return `<input ${a} type="number" ${s.min != null ? `min="${s.min}"` : ""} ${s.max != null ? `max="${s.max}"` : ""} value="${esc(v ?? "")}">`;
  return `<input ${a} ${s.type === "secret" ? `type="password" autocomplete="new-password" placeholder="not shown"` : ""} value="${esc(v ?? "")}">`;
}

function tcsRender() {
  const p = tcsPage(), d = TCS.data;
  if (!d) return;
  if (p.kind === "list") return tcsRenderList(d);
  const find = $("#tcs-find").value.trim().toLowerCase(), comparing = !!TCS.other;
  let html = "", later = "", tables = "";
  for (const g of d.groups) {
    const rows = g.settings.filter((s) => (!find || (s.name + " " + g.name).toLowerCase().includes(find)) && (!comparing || (tcsDiffers(s) && tcsCan(s))));
    if (!rows.length) continue;
    const quiet = /^(Readings|Alarms): /.test(g.name) && !find && !comparing;
    const block = `<details class="tcs-group" ${quiet ? "" : "open"}><summary>${esc(g.name)} <span class="hint">${rows.length}</span></summary>
      <table class="tcs-table"><tbody>${rows.map((s) => {
        const v = s.id in TCS.edits ? TCS.edits[s.id] : s.value;
        const notes = [];
        if (s.restart) notes.push("takes effect when the card restarts");
        if (s.careful) notes.push(s.careful);
        if (s.unread) notes.push("the ARC doesn't show this one's present value");
        if (s.type === "int" && s.min != null && tcsCan(s)) notes.push(`${s.min} to ${s.max}`);
        return `<tr class="${s.id in TCS.edits ? "tcs-edited" : ""}"><td>${esc(s.name)}</td>
          <td>${tcsCan(s) ? tcsInput(s, s.id, v) : `<span class="mono">${esc(tcsText(s, s.value))}</span>`}</td>
          ${comparing ? `<td class="mono">${esc(tcsText(s, TCS.other[s.id]))} <button class="small" data-tcs-take="${esc(s.id)}">take</button></td>` : ""}
          <td class="hint">${esc(notes.join("; "))}</td></tr>`;
      }).join("")}</tbody></table></details>`;
    if (/^(Readings|Alarms): /.test(g.name)) later += block; else html += block;
  }
  if (!comparing) (d.tables || []).forEach((t) => {
    if (find && !t.name.toLowerCase().includes(find)) return;
    if (!t.rows) {
      tables += `<details class="tcs-group" data-tcs-table="${esc(t.name)}"><summary>${esc(t.name)}</summary><p class="hint">reading…</p></details>`;
      return;
    }
    tables += `<details class="tcs-group" open><summary>${esc(t.name)} <span class="hint">${t.rows.length} rows</span></summary>
      <table class="tcs-table"><thead><tr><th></th>${t.columns.map((c) => `<th>${esc(c.name)}</th>`).join("")}</tr></thead>
      <tbody>${t.rows.map((r, i) => `<tr><td>${i + 1}</td>${t.columns.map((c, k) => {
        const key = `${c.id}/${i + 1}`;
        return `<td>${tcsCan(c) && r[k] != null ? tcsInput(c, key, key in TCS.edits ? TCS.edits[key] : r[k]) : esc(r[k] ?? "")}</td>`;
      }).join("")}</tr>`).join("")}</tbody></table></details>`;
  });
  html += tables + later;
  if (comparing && html) html = `<p><button id="tcs-take-all" class="small">Take all of these</button>
    <span class="hint">fills them in here; nothing is sent until Apply</span></p>` + html;
  $("#tcs-body").innerHTML = html || `<p class="hint">${comparing ? "no differences" : "no setting by that name"}</p>`;
  tcsBar();
}

function tcsRenderList(d) {
  const field = (f, w) => `<label>${f} <input data-tcl-${w}="${f}" style="width:9em"></label>`;
  $("#tcs-body").innerHTML = `<pre class="mono-block">${esc(d.output)}</pre>
    <div class="form-row">${d.add.map((f) => field(f, "add")).join("")}<button id="tcl-add" class="accent small">Add</button></div>
    <div class="form-row">${d.delete.map((f) => field(f, "delete")).join("")}<button id="tcl-delete" class="small danger">Delete</button></div>`;
  tcsBar();
}

// where a setting's description lives, for a plain id or "id/row"
function tcsFind(key) {
  const s = tcsRows(TCS.data).find((x) => x.id === key);
  if (s) return s;
  const [id, row] = key.split("/");
  for (const t of (TCS.data?.tables || []).filter((x) => x.rows)) {
    const k = t.columns.findIndex((c) => c.id === id);
    if (k >= 0) return { ...t.columns[k], name: `${t.columns[k].name} (${row})`, value: t.rows[row - 1][k] };
  }
  return null;
}

function tcsBar() {
  const p = tcsPage(), n = Object.keys(TCS.edits).length, card = p?.kind === "card";
  $("#tcs-bar").hidden = !p || p.kind === "list";
  $("#tcs-apply").disabled = $("#tcs-discard").disabled = !n;
  $("#tcs-apply").textContent = n ? `Apply ${n} change${n > 1 ? "s" : ""}` : "Apply";
  $("#tcs-all-label").hidden = !card || (p.parts.length < 2);
  $("#tcs-all-text").textContent = p?.id === "modem" ? "to every modem on this card" : "to all of them";
  $$("#tcs-bar [data-tcs-do]").forEach((b) => { b.hidden = !card || !(b.dataset.pages || p.id).split(",").includes(p.id); });
  $("#tcs-note").textContent = !card ? "the ARC saves by itself after Apply"
    : "a change works at once; Save keeps it when the card restarts";
}

function tcsEdit(key, value) {
  const s = tcsFind(key);
  if (!s) return;
  if (String(s.value ?? "") === String(value)) delete TCS.edits[key];
  else TCS.edits[key] = value;
}

$("#tcs-body").addEventListener("change", (e) => {
  const key = e.target.dataset?.tcs;
  if (!key) return;
  tcsEdit(key, e.target.value);
  e.target.closest("tr").classList.toggle("tcs-edited", key in TCS.edits);
  tcsBar();
});
$("#tcs-body").addEventListener("click", async (e) => {
  const take = e.target.dataset?.tcsTake;
  if (take) { tcsEdit(take, TCS.other[take]); tcsRender(); }
  if (e.target.id === "tcs-take-all") {
    const own = tcsRows(TCS.data).filter((s) => tcsDiffers(s) && tcsCan(s));
    own.filter((s) => !s.own && !s.careful).forEach((s) => tcsEdit(s.id, TCS.other[s.id]));
    const left = own.filter((s) => s.own || s.careful).map((s) => s.name);
    tcsRender();
    if (left.length) toast("left alone: " + left.join(", "));
  }
  const what = { "tcl-add": "add", "tcl-delete": "delete" }[e.target.id];
  if (what) {
    const values = Object.fromEntries($$(`#tcs-body [data-tcl-${what}]`).map((i) => [i.getAttribute(`data-tcl-${what}`), i.value]));
    if (what === "delete" && !confirm(`Delete ${Object.values(values).join(" ")}?`)) return;
    const r = await busy(e.target, () => api("/api/tc/lists", { body: { list: TCS.page, action: what, values } })).catch(() => null);
    if (!r) return;
    toast(r.ok ? "done and saved" : r.errors.map((x) => x.output).join("; "), !r.ok);
    await tcsLoad();
  }
});

$("#tcs-body").addEventListener("toggle", async (e) => {
  const name = e.target.dataset?.tcsTable, seq = TCS.seq;
  if (!name || !e.target.open) return;
  try {
    const t = await api(`/api/tc/settings?page=${TCS.page}&inst=${encodeURIComponent(TCS.part)}&table=${encodeURIComponent(name)}`);
    if (seq !== TCS.seq) return;
    TCS.data.tables = TCS.data.tables.map((x) => x.name === name ? t : x);
    tcsRender();
  } catch (err) { toast(err.message, true); }
}, true);                                       // toggle doesn't bubble

const tcsLeave = () => !Object.keys(TCS.edits).length || confirm("Drop the changes you haven't applied?");
$("#tcs-page").addEventListener("change", (e) => {
  if (!tcsLeave()) { e.target.value = TCS.page; return; }
  TCS.page = e.target.value;
  tcsParts();
  tcsLoad().catch((err) => toast(err.message, true));
});
$("#tcs-part").addEventListener("change", (e) => {
  if (!tcsLeave()) { e.target.value = TCS.part; return; }
  TCS.part = e.target.value;
  tcsParts();
  tcsLoad().catch((err) => toast(err.message, true));
});
$("#tcs-with").addEventListener("change", () => tcsCompare().catch((err) => toast(err.message, true)));
$("#tcs-find").addEventListener("input", tcsRender);
$("#tcs-refresh").addEventListener("click", (e) => { 
  if (!tcsLeave()) return;
  TCS.edits = {};
  busy(e.target, () => loadTcSettings(true)).catch(() => {});
});
$("#tcs-discard").addEventListener("click", () => { TCS.edits = {}; tcsRender(); });

$("#tcs-apply").addEventListener("click", async (e) => {
  const p = tcsPage(), keys = Object.keys(TCS.edits), all = !$("#tcs-all-label").hidden && $("#tcs-all").checked;
  const insts = !all ? [TCS.part] : p.parts.map(([id]) => id)
    .filter((id) => p.id !== "modem" || id.slice(0, -3) === TCS.part.slice(0, -3));
  const lines = keys.map((k) => {
    const s = tcsFind(k);
    return `${s.name}: ${s.type === "secret" || s.unread ? "" : tcsText(s, s.value) + " → "}${tcsText(s, TCS.edits[k])}${s.careful ? `\n   CAREFUL: ${s.careful}` : ""}`;
  });
  const where = insts.map((id) => p.parts.find((x) => x[0] === id)?.[1]).filter(Boolean);
  if (!confirm(`${p.title}${where.length ? ` (${where.length > 4 ? where.length + " of them" : where.join(", ")})` : ""}\n\n${
    lines.slice(0, 25).join("\n")}${lines.length > 25 ? `\n… and ${lines.length - 25} more` : ""}`)) return;
  const restart = keys.some((k) => tcsFind(k).restart);
  const r = await busy(e.target, () => api("/api/tc/settings", { body: { page: p.id, insts, set: TCS.edits } })).catch(() => null);
  if (!r) return tcsBar();
  const bad = r.results ? r.results.filter((x) => !x.ok).map((x) => `${x.name}: ${x.error}`)
    : r.errors.map((x) => `${x.command}: ${x.output}`);
  $("#tcs-result").hidden = !bad.length;
  $("#tcs-result").textContent = bad.join("\n");
  toast(bad.length ? `${bad.length} not done, see the list` : restart
    ? "set; it takes effect after Save and Restart card" : p.kind === "card" ? "set; Save keeps it" : "set and saved", !!bad.length);
  await tcsLoad().catch((err) => toast(err.message, true));
});

const TCS_ASK = {
  restart: "Restart this card? Every call on it is cut off, and changes that aren't saved are lost.",
  factory: "Go back to factory defaults? On the modem and T1 pages this is the whole card.",
  restore: "Drop everything since the last save?",
  refresh: "Give this template's settings to its modems? They lose their own changes.",
};
$$("#tcs-bar [data-tcs-do]").forEach((b) => b.addEventListener("click", async () => {
  const action = b.dataset.tcsDo;
  if (action !== "save" && !tcsLeave()) return;
  if (TCS_ASK[action] && !confirm(TCS_ASK[action])) return;
  const ok = await busy(b, () => api("/api/tc/settings/action", { body: { page: TCS.page, inst: TCS.part, action } })).catch(() => null);
  if (!ok) return;
  toast(action === "restart" ? "restarting; the card is back in about two minutes" : "done");
  if (action === "restore" || action === "factory") await tcsLoad().catch((err) => toast(err.message, true));
}));
$("#tcs-clock").addEventListener("click", (e) => busy(e.target, async () => {
  await api("/api/tc/clock", { body: {} });
  toast("both clocks set to this server's time");
  await tcsLoad();
}).catch(() => {}));
