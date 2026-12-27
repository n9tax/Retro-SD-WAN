"use strict";
// Telephone directories (/directory): a sheet of paper on the screen, its editor,
// and the browser's own print. What a directory holds: see router/phonebook.py.
const $ = (s) => document.querySelector(s), $$ = (s) => [...document.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
let BOOKS = [], BOOK = null, MAPS = [], KNOWN = null;
let EDIT = false, DIRTY = false, PAST = [], INTO = null;       // INTO: the list that found numbers go to

async function api(path, body) {
  const r = await fetch(path, body === undefined ? {} : { method: "POST", body: JSON.stringify(body), headers: { "Content-Type": "application/json" } });
  const d = await r.json().catch(() => ({}));
  if (r.status === 401 && d.login) { location.href = "/login.html?next=/directory"; throw new Error("sign in first"); }
  if (!r.ok) throw Object.assign(new Error(d.error || r.statusText), { status: r.status });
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

// ---------- the sheet ----------
const newId = () => "s" + Math.random().toString(36).slice(2, 10);
const mapOf = (s) => (s.map ? MAPS.find((m) => m.id === s.map) : MAPS[0]);
const plainNumber = (n) => /^[\d*#]+$/.test(n);
const lost = (n) => KNOWN && plainNumber(n) && !KNOWN.some((k) => k.number === n);

function podsHtml(s) {
  const pods = mapOf(s)?.pods || [];
  if (!pods.length) return `<p class="snote">${MAPS.length ? "That show map has no numbers." : "There is no show map yet."}</p>`;
  return `<div class="pods">${pods.map((p) => `<div class="pod"><h3>${esc(p.name || "Other tables")}</h3>${p.rows.map(([t, n]) =>
    `<div><span>Table ${esc(t)}</span><b>${esc(n)}</b></div>`).join("")}</div>`).join("")}</div>`;
}

const isWide = (s) => s.wide || s.kind === "tables";
function sectionHtml(s) {
  // a short list stays in one piece, a long one runs on in the next column or page
  return `<section class="${isWide(s) ? "wide" : s.rows.length <= 20 ? "whole" : ""}">${s.title ? `<h2>${esc(s.title)}</h2>` : ""}${s.note ? `<p class="snote">${esc(s.note)}</p>` : ""}
    ${s.kind === "tables" ? podsHtml(s) : s.rows.filter((r) => r.number || r.name || r.note).map((r) => `<div class="row"><span class="n">${esc(r.number)}</span><span class="t">${esc(r.name)}${r.note ? `<small>${esc(r.note)}</small>` : ""}</span></div>`).join("")}</section>`;
}

function sheetHtml(sections) {                       // lists side by side in columns, wide ones between them
  let html = "", open = false;
  for (const s of sections) {
    if (isWide(s) === open) { html += open ? "</div>" : '<div class="cols">'; open = !open; }
    html += sectionHtml(s);
  }
  return html + (open ? "</div>" : "");
}

const field = (path, value, label, more = "") => `<input data-f="${path}" value="${esc(value)}" placeholder="${label}" aria-label="${label}" ${more}>`;
const area = (path, value, label) => `<textarea data-f="${path}" rows="${Math.max(1, String(value).split("\n").length)}" placeholder="${label}" aria-label="${label}">${esc(value)}</textarea>`;

function sectionEditor(s, i) {
  const last = BOOK.sections.length - 1;
  const rows = s.kind !== "list" ? "" : s.rows.map((r, j) => `<div class="row">
      <span class="n">${field(`${i}.${j}.number`, r.number, "Number", 'maxlength="30"')}${lost(r.number) ? '<span class="unk">no such number seen</span>' : ""}</span>
      <span class="t">${field(`${i}.${j}.name`, r.name, "What it is", 'maxlength="100"')}<small>${field(`${i}.${j}.note`, r.note, "Small print (optional)", 'maxlength="200"')}</small></span>
      <span class="btns"><button data-row="up" data-at="${i}.${j}" title="Up" ${j ? "" : "disabled"}>&uarr;</button><button data-row="down" data-at="${i}.${j}" title="Down" ${j < s.rows.length - 1 ? "" : "disabled"}>&darr;</button><button data-row="del" data-at="${i}.${j}" title="Remove this number">&times;</button></span></div>`).join("");
  const maps = `<label>Map <select data-map="${i}"><option value="">the one saved last</option>${MAPS.map((m) => `<option value="${esc(m.id)}" ${s.map === m.id ? "selected" : ""}>${esc(m.name)}</option>`).join("")}</select></label>`;
  return `<section class="${isWide(s) ? "wide" : ""}" data-sec="${i}">
    <h2>${field(`${i}.title`, s.title, "Heading", 'maxlength="80"')}</h2>
    <div class="bar"><button data-sec-act="up" data-at="${i}" ${i ? "" : "disabled"}>Move up</button><button data-sec-act="down" data-at="${i}" ${i < last ? "" : "disabled"}>Move down</button>
      ${s.kind === "list" ? `<button data-sec-act="sort" data-at="${i}" title="By number">Sort</button><label><input type="checkbox" data-wide="${i}" ${s.wide ? "checked" : ""}> full width</label>` : maps}
      <button data-sec-act="del" data-at="${i}">Remove</button></div>
    <div class="snote">${area(`${i}.note`, s.note, "Text under the heading (optional)")}</div>
    ${s.kind === "tables" ? podsHtml(s) : rows + `<div class="bar"><button data-sec-act="row" data-at="${i}">Add a number</button></div>`}</section>`;
}

function draw(edit = EDIT) {
  const p = $("#d-paper"), b = BOOK;
  p.className = b?.size || "normal";
  p.style.setProperty("--cols", b?.columns || 2);
  document.body.classList.toggle("editing", edit);
  if (!b) p.innerHTML = '<p class="none">No directory yet. Press New to make one.</p>';
  else if (edit) p.innerHTML = `<h1>${field("name", b.name, "Name of the directory", 'maxlength="80"')}</h1><div class="intro">${area("intro", b.intro, "Text under the name (optional)")}</div><div class="secs">${b.sections.map(sectionEditor).join("")}</div>`;
  else p.innerHTML = `<h1>${esc(b.name)}</h1>${b.intro ? `<p class="intro">${esc(b.intro)}</p>` : ""}${sheetHtml(b.sections)}`;
  document.title = (b ? b.name + " · " : "") + "Directory";
}

function bar() {
  $("#d-pick").innerHTML = BOOKS.map((b) => `<option value="${esc(b.id)}">${esc(b.name)}</option>`).join("") + (BOOK && !BOOK.id ? '<option value="">new directory</option>' : "");
  $("#d-pick").value = BOOK?.id || "";
  $("#d-pick").hidden = !BOOKS.length && !BOOK;
  $("#d-dirty").hidden = !DIRTY;
  $("#d-edit").textContent = !BOOK ? "New" : EDIT ? "Done" : "Edit";
  $("#d-print").disabled = !BOOK;
  $("#d-tools").hidden = !EDIT;
  $("[data-act=undo]").disabled = !PAST.length;
  $("[data-act=drop]").disabled = !BOOK?.id;
  if (BOOK) $$("[data-top]").forEach((s) => (s.value = BOOK[s.dataset.top]));
  if (!EDIT) $("#d-found").hidden = true;
}

function use(book) {
  BOOK = book;
  DIRTY = false;
  PAST = [];
  INTO = null;
  if (book?.id) history.replaceState(null, "", "?id=" + encodeURIComponent(book.id));
  draw();
  bar();
}

// ---------- changing it ----------
function keep() {                                    // the state before a change, for Undo
  const now = JSON.stringify(BOOK);
  if (PAST.at(-1) !== now) PAST.push(now);
  if (PAST.length > 100) PAST.shift();
}
function change(fn) {
  keep();
  fn();
  DIRTY = true;
  draw();
  bar();
  drawFound();
}
const move = (list, i, by) => list.splice(i + by, 0, ...list.splice(i, 1));
const focusOn = (path) => $(`#d-paper [data-f="${path}"]`)?.focus();
const newBook = () => ({ name: "", intro: "", columns: 2, size: "normal", sections: [{ id: newId(), title: "Special numbers", note: "", wide: false, kind: "list", rows: [{ number: "", name: "", note: "" }] }] });

$("#d-paper").addEventListener("focusin", (e) => {
  if (e.target.dataset.f) { e.target.was = JSON.stringify(BOOK); }
  const s = e.target.closest("[data-sec]");
  if (s && BOOK.sections[s.dataset.sec]?.kind === "list") { INTO = BOOK.sections[s.dataset.sec].id; drawFound(); }
});
$("#d-paper").addEventListener("input", (e) => {
  const f = e.target.dataset.f;
  if (!f) return;
  if (e.target.was) { if (PAST.at(-1) !== e.target.was) PAST.push(e.target.was); e.target.was = null; }      // one Undo per visit to a field
  const [i, j, k] = f.split(".");
  if (j === undefined) BOOK[i] = e.target.value;
  else if (k === undefined) BOOK.sections[i][j] = e.target.value;
  else BOOK.sections[i].rows[j][k] = e.target.value;
  if (e.target.tagName === "TEXTAREA") e.target.rows = Math.max(1, e.target.value.split("\n").length);
  DIRTY = true;
  bar();
});
$("#d-paper").addEventListener("change", (e) => {
  const d = e.target.dataset;
  if (d.wide !== undefined) change(() => (BOOK.sections[d.wide].wide = e.target.checked));
  if (d.map !== undefined) change(() => (BOOK.sections[d.map].map = e.target.value || null));
  if (/\.number$/.test(d.f || "")) {
    const cell = e.target.parentElement;
    cell.querySelector(".unk")?.remove();
    if (lost(e.target.value.trim())) cell.insertAdjacentHTML("beforeend", '<span class="unk">no such number seen</span>');
    drawFound();
  }
});
$("#d-paper").addEventListener("keydown", (e) => {
  const m = /^(\d+)\.(\d+)\.\w+$/.exec(e.target.dataset?.f || "");
  if (e.key !== "Enter" || !m) return;               // Enter: the next number
  e.preventDefault();
  const i = +m[1], j = +m[2] + 1;
  change(() => BOOK.sections[i].rows.splice(j, 0, { number: "", name: "", note: "" }));
  focusOn(`${i}.${j}.number`);
});
const byNumber = (a, b) => a.number.length - b.number.length || a.number.localeCompare(b.number);
$("#d-paper").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  const [i, j] = b.dataset.at.split(".").map(Number), s = BOOK.sections[i];
  const what = b.dataset.row, sec = b.dataset.secAct;
  if (what === "del") change(() => s.rows.splice(j, 1));
  else if (what) change(() => move(s.rows, j, what === "up" ? -1 : 1));
  else if (sec === "del") { if (confirm(`Remove "${s.title || "this part"}" from the directory?`)) change(() => BOOK.sections.splice(i, 1)); }
  else if (sec === "sort") change(() => s.rows.sort(byNumber));
  else if (sec === "row") { change(() => s.rows.push({ number: "", name: "", note: "" })); focusOn(`${i}.${s.rows.length - 1}.number`); }
  else if (sec) change(() => move(BOOK.sections, i, sec === "up" ? -1 : 1));
});
$$("[data-top]").forEach((x) => x.addEventListener("change", () => change(() => (BOOK[x.dataset.top] = x.dataset.top === "columns" ? +x.value : x.value))));

// ---------- numbers that aren't in it ----------
function drawFound() {
  const box = $("#d-found");
  if (box.hidden || !KNOWN) return;
  const have = new Set(BOOK.sections.flatMap((s) => (s.kind === "list" ? s.rows.map((r) => r.number.trim()) : (mapOf(s)?.pods || []).flatMap((p) => p.rows.flatMap((r) => r[1].split(" / "))))));
  const left = KNOWN.filter((k) => !have.has(k.number)), into = BOOK.sections.find((s) => s.id === INTO && s.kind === "list") || BOOK.sections.find((s) => s.kind === "list");
  const list = (rows) => rows.map((k) => `<div class="f"><b>${esc(k.number)}</b><span>${esc(k.what || "phone line")}<small>${esc(k.where)}</small></span><button class="small" data-add="${esc(k.number)}">Add</button></div>`).join("");
  const special = left.filter((k) => k.special), lines = left.filter((k) => !k.special), top = box.scrollTop;
  box.innerHTML = `<h3>Not in this directory <button class="small" data-act="found">Close</button></h3>
    <p class="hint">Add puts it in "${esc(into?.title || "a new list")}". Click into another list first to put it there.</p>
    <h4>Special numbers</h4>${list(special) || '<p class="hint">All of them are in.</p>'}${lines.length ? `<h4>Single phone lines</h4>${list(lines)}` : ""}`;
  box.scrollTop = top;
}
$("#d-found").addEventListener("click", (e) => {
  const k = KNOWN?.find((x) => x.number === e.target.dataset.add);
  if (!k) return;
  change(() => {
    let s = BOOK.sections.find((x) => x.id === INTO && x.kind === "list") || BOOK.sections.find((x) => x.kind === "list");
    if (!s) BOOK.sections.unshift(s = { id: newId(), title: "Special numbers", note: "", wide: false, kind: "list", rows: [] });
    s.rows = [...s.rows.filter((r) => r.number || r.name || r.note), { number: k.number, name: k.what, note: "" }];
  });
});

// ---------- the buttons ----------
async function save(as) {
  const book = { ...BOOK, name: as || BOOK.name.trim() };
  let d;
  try { d = await api("/api/phonebook/save", { book, id: as ? null : BOOK.id, rev: BOOK.rev }); } catch (e) {
    if (e.status !== 409) throw e;
    if (!confirm("Somebody else saved this directory meanwhile. Save yours over theirs?")) return;
    const theirs = (await api("/api/phonebook?id=" + encodeURIComponent(BOOK.id))).book;
    d = await api("/api/phonebook/save", { book, id: BOOK.id, rev: theirs.rev });
  }
  BOOKS = d.books;
  const into = INTO;
  use(d.book);
  INTO = into;
  drawFound();
  toast("Saved");
}
const leave = () => !DIRTY || confirm("Leave without saving your changes?");
const ACTS = {
  list: () => { change(() => BOOK.sections.push({ id: newId(), title: "", note: "", wide: false, kind: "list", rows: [{ number: "", name: "", note: "" }] })); focusOn(`${BOOK.sections.length - 1}.title`); },
  tables: () => change(() => BOOK.sections.push({ id: newId(), title: "Tables", note: "", wide: true, kind: "tables", map: null })),
  async found() {
    $("#d-found").hidden = !$("#d-found").hidden;
    if (!$("#d-found").hidden) { await look(); drawFound(); }
  },
  undo: () => { if (!PAST.length) return; BOOK = JSON.parse(PAST.pop()); DIRTY = true; draw(); bar(); drawFound(); },
  new: () => { if (!leave()) return; EDIT = true; use(newBook()); DIRTY = true; bar(); focusOn("name"); look(); },
  async as() { const n = prompt("Save it under which name?", BOOK.name); if (n?.trim()) await save(n.trim()); },
  async drop() {
    if (!confirm(`Delete the directory "${BOOK.name}"? This can't be undone.`)) return;
    BOOKS = (await api("/api/phonebook/delete", { id: BOOK.id })).books;
    EDIT = false;
    DIRTY = false;
    await open();
  },
  save: () => save(),
};
document.addEventListener("click", (e) => {
  const a = e.target.closest("[data-act]")?.dataset.act;
  if (a) Promise.resolve(ACTS[a]()).catch((x) => toast(x.message, true));
});
async function look() {
  try { KNOWN = (await api("/api/phonebook/known")).numbers; } catch (e) { toast(e.message, true); }
  if (EDIT && KNOWN && !$("#d-paper").contains(document.activeElement)) draw();
}
$("#d-edit").addEventListener("click", async () => {
  if (!BOOK) return ACTS.new();
  if (EDIT && DIRTY) {
    if (confirm("Save your changes?")) { try { await save(); } catch (e) { return toast(e.message, true); } if (DIRTY) return; }
    else if (!confirm("Throw them away?")) return;
    else { EDIT = false; return open(BOOK.id); }
  }
  EDIT = !EDIT;
  draw();
  bar();
  if (EDIT) look();
});
$("#d-print").addEventListener("click", () => print());
addEventListener("beforeprint", () => draw(false));      // the sheet, not its editor
addEventListener("afterprint", () => draw());
$("#d-pick").addEventListener("change", (e) => {
  if (!leave()) return bar();
  EDIT = false;
  open(e.target.value).catch((x) => toast(x.message, true));
});
addEventListener("keydown", (e) => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s" && EDIT) { e.preventDefault(); save().catch((x) => toast(x.message, true)); }
});
addEventListener("beforeunload", (e) => { if (DIRTY) e.preventDefault(); });

async function open(id) {
  const d = await api("/api/phonebook" + (id ? "?id=" + encodeURIComponent(id) : ""));
  BOOKS = d.books;
  MAPS = d.maps;
  if (id && !d.book) return open();                  // that one is gone
  use(d.book);
}
open(new URLSearchParams(location.search).get("id")).catch((e) => toast(e.message, true));
