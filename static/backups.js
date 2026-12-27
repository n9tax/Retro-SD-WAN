"use strict";
// ---------- config backups ----------
let BK = null;        // /api/backups summary
let BK_DEV = null;    // device open in the viewer
let BK_VERS = [];

const fmtWhen = (t) => t ? new Date(t * 1000).toLocaleString() : "—";

async function loadBackups() {
  BK = await api("/api/backups");
  renderBackups();
}

function renderBackups() {
  const b = BK;
  $("#bk-auto").checked = b.settings.enabled !== false;
  $("#bk-hours").value = b.settings.interval_hours ?? 24;
  $("#bk-keep").value = b.settings.keep ?? 100;
  $("#bk-status").textContent = b.running ? "a backup is running…"
    : [b.last_run ? `last run ${fmtWhen(b.last_run)}` : "no backup run yet",
       b.next_run ? `next automatic run ${fmtWhen(Math.max(b.next_run, Date.now() / 1000))}` : "automatic backups are off"]
      .join(" · ");
  $("#bk-table tbody").innerHTML = b.devices.map((d) => {
    const [h, status] = d.off ? ["unknown", "deactivated"]
      : d.error && (!d.last_ok || d.last_attempt > d.last_ok)
      ? ["bad", `failed: ${d.error}`]
      : !d.versions ? ["unknown", "never backed up"]
      : d.changed_last_run && d.versions === 1 ? ["ok", "first backup"]
      : d.changed_last_run ? ["warn", "changed in the last run"]
      : ["ok", "unchanged"];
    return `<tr><td>${hdot(h)}</td><td>${esc(d.name)}${d.hostname ? ` <span class="dim">${esc(d.hostname)}</span>` : ""}</td>
      <td>${fmtWhen(d.last_ok)}</td><td>${fmtWhen(d.last_change)}</td>
      <td class="num">${d.versions}</td><td class="${h === "bad" ? "bad" : h === "warn" ? "" : "dim"}">${esc(status)}</td>
      <td style="white-space:nowrap">${d.off ? "" : `<button class="small" data-bk-one="${esc(d.id)}">back up</button>`}
        ${d.versions ? `<button class="small" data-bk-view="${esc(d.id)}">view</button>` : ""}</td></tr>`;
  }).join("");
  $$("#bk-table [data-bk-one]").forEach((btn) => btn.addEventListener("click", () =>
    runBackup(btn, [btn.dataset.bkOne])));
  $$("#bk-table [data-bk-view]").forEach((btn) => btn.addEventListener("click", () =>
    openBackup(btn.dataset.bkView).catch((e) => toast(e.message, true))));
}

async function runBackup(btn, devices) {
  await busy(btn, async () => {
    const r = await api("/api/backups/run", { body: { devices } });
    BK = r;
    renderBackups();
    const changed = r.results.filter((x) => x.changed).length;
    const failed = r.results.filter((x) => !x.ok);
    toast(`${r.results.length} backed up · ${changed} changed` +
          (failed.length ? ` · ${failed.length} failed` : ""), failed.length > 0);
    if (BK_DEV && r.results.some((x) => x.device === BK_DEV)) openBackup(BK_DEV).catch(() => {});
  });
}
$("#bk-run").addEventListener("click", (e) => runBackup(e.target, null));
$("#bk-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const hours = Math.min(720, Math.max(1, Number($("#bk-hours").value) || 24));
    const keep = Math.min(10000, Math.max(1, Number($("#bk-keep").value) || 100));
    await api("/api/settings", { body: { backups: { enabled: $("#bk-auto").checked,
                                                  interval_hours: hours, keep } } });
    toast("backup settings saved");
    await loadBackups();
  }));

async function openBackup(dev) {
  BK_DEV = dev;
  const d = await api(`/api/backups/${encodeURIComponent(dev)}/versions`);
  BK_VERS = d.versions.slice().reverse();           // newest first
  const name = BK.devices.find((x) => x.id === dev)?.name || dev;
  $("#bk-view-title").textContent = `${name} — ${BK_VERS.length} version${BK_VERS.length === 1 ? "" : "s"}`;
  $("#bk-ver").innerHTML = BK_VERS.map((v, i) =>
    `<option value="${v.id}">${fmtWhen(v.t)}${i === 0 ? " (latest)" : ""}</option>`).join("");
  fillFrom();
  $("#bk-view").hidden = false;
  await showBackupDiff();
  $("#bk-view").scrollIntoView({ behavior: "smooth", block: "start" });
}
function fillFrom() {
  const cur = $("#bk-ver").value;
  const older = BK_VERS.filter((v) => v.id < cur);
  $("#bk-from").innerHTML = older.map((v) => `<option value="${v.id}">${fmtWhen(v.t)}</option>`).join("")
    || `<option value="${cur}">(no earlier version)</option>`;
  $("#bk-dl").href = `/api/backups/${encodeURIComponent(BK_DEV)}/${cur}`;
}
async function showBackupDiff() {
  const to = $("#bk-ver").value, from = $("#bk-from").value;
  const d = await api(`/api/backups/${encodeURIComponent(BK_DEV)}/diff?from=${from}&to=${to}`);
  $("#bk-diff-sum").textContent = from === to ? "the first backup of this device — nothing to compare with"
    : `${d.added} line${d.added === 1 ? "" : "s"} added, ${d.removed} removed`;
  $("#bk-out").innerHTML = from === to ? `<span class="dim">choose “Full config” to see it</span>`
    : !d.diff ? `<span class="dim">no differences</span>`
    : d.diff.split("\n").map((l) =>
        `<span class="${l.startsWith("@@") ? "hunk" : l.startsWith("+") ? "add" : l.startsWith("-") ? "del" : ""}">${esc(l)}</span>`)
        .join("\n");
}
async function showBackupFull() {
  const text = await api(`/api/backups/${encodeURIComponent(BK_DEV)}/${$("#bk-ver").value}`);
  $("#bk-diff-sum").textContent = "";
  $("#bk-out").textContent = text;
}
$("#bk-ver").addEventListener("change", () => { fillFrom(); showBackupDiff().catch((e) => toast(e.message, true)); });
$("#bk-from").addEventListener("change", () => showBackupDiff().catch((e) => toast(e.message, true)));
$("#bk-show-diff").addEventListener("click", (e) => busy(e.target, showBackupDiff));
$("#bk-show-full").addEventListener("click", (e) => busy(e.target, showBackupFull));

