"use strict";
// ---------- Logs: what the gear has to say ----------
let LG = null, LG_ROWS = [], LG_ASK = 0;
const LG_LEVEL = ["critical", "critical", "critical", "error", "warning", "notice", "info", "debug"];
const lgWhen = (t) => {
  const d = new Date(t * 1000), time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  return d.toDateString() === new Date().toDateString() ? time : `${d.toLocaleDateString([], { month: "short", day: "numeric" })} ${time}`;
};
const lgQuery = (more = {}) => new URLSearchParams({ who: $("#lg-who").value, level: $("#lg-level").value,
  hours: $("#lg-hours").value, q: $("#lg-q").value.trim(), ...more });

function lgRow(m) {
  return `<tr class="lg-${LG_LEVEL[m.level]}"><td class="lg-t">${lgWhen(m.t)}</td><td title="${esc(m.ip)}">${esc(m.who)}</td>
    <td class="lg-l">${LG_LEVEL[m.level]}</td><td class="mono">${esc(m.code)}</td><td class="lg-m">${esc(m.text)}</td></tr>`;
}
function lgRender(more) {
  $("#lg-table tbody").innerHTML = LG_ROWS.map(lgRow).join("") || `<tr><td colspan="5" class="hint">${
    $("#lg-q").value.trim() || $("#lg-who").value || $("#lg-level").value !== "7" || $("#lg-hours").value !== "0"
      ? "nothing matches" : "no messages yet; point your gear here below"}</td></tr>`;
  if (more !== undefined) $("#lg-older").hidden = !more;
}
async function lgSearch() {
  const ask = ++LG_ASK, r = await api("/api/logs?" + lgQuery());
  if (ask !== LG_ASK) return;                       // a newer question is on its way
  LG_ROWS = r.rows;
  lgRender(r.more);
}
async function lgTick() {
  if (!$("#tab-logs").classList.contains("active") || document.hidden || !$("#lg-live").checked || !LG) return;
  if (!getSelection().isCollapsed) return;          // somebody is copying a line
  const ask = LG_ASK;
  try {
    const r = await api("/api/logs?" + lgQuery({ after: LG_ROWS[0]?.id ?? 0 }));
    if (ask !== LG_ASK || !r.rows.length) return;
    LG_ROWS = r.rows.concat(LG_ROWS).slice(0, 2000);
    lgRender();
  } catch { /* the next tick asks again */ }
}

async function lgState() {
  const d = LG = await api("/api/logs/state"), st = $("#lg-state");
  st.textContent = d.running ? (d.error || "on") : d.error || "off";
  st.className = "tc-pill " + (d.error ? "bad" : d.running ? "good" : "");
  $("#lg-switch").textContent = d.enabled ? "Switch off" : "Switch on";
  ["#lg-switch", "#lg-all", "#lg-keep"].forEach((s) => { $(s).hidden = !d.admin; });
  $("#lg-lost").hidden = !d.lost;
  $("#lg-lost").textContent = `${d.lost} messages came in faster than they could be stored and are lost.`;
  const who = $("#lg-who").value, all = [...d.gear, ...d.others];
  $("#lg-who").innerHTML = `<option value="">everything</option>` + all.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("");
  if (all.some((x) => x.id === who)) $("#lg-who").value = who;
  $("#lg-gear tbody").innerHTML = all.map((x) => {
    const can = ["router", "switch", "tc"].includes(x.role);
    return `<tr><td>${esc(x.name)}</td><td class="mono">${esc(x.address)}</td><td>${x.last ? lgWhen(x.last) : "never"}</td>
      <td class="num">${x.day ?? 0}</td><td class="num${x.bad ? " bad" : ""}">${x.bad ?? 0}</td>
      <td class="mono">${x.to ? esc(x.to.join(", ")) || "nowhere" : ""}</td>
      <td>${x.off ? "deactivated" : d.admin && can ? `<button class="small" data-lg="${esc(x.id)}">Point here</button>` : can ? "" : "set up on the device"}</td></tr>`;
  }).join("") || `<tr><td colspan="7" class="hint">no gear yet</td></tr>`;
  $("#lg-days").value = d.days;
  $("#lg-max").value = d.max_mb;
  $("#lg-size").textContent = `${d.size_mb} MB used now`;
}
async function loadLogs() { await Promise.all([lgState(), lgSearch()]); }

const lgTell = (text) => { $("#lg-told").hidden = !text; $("#lg-told").textContent = text; };
const lgPoint = (device, preview) => api("/api/logs/point", { body: { device, preview } });
$("#lg-refresh").addEventListener("click", (e) => busy(e.target, loadLogs).catch(() => {}));
$("#lg-older").addEventListener("click", (e) => busy(e.target, async () => {
  const ask = LG_ASK, r = await api("/api/logs?" + lgQuery({ before: LG_ROWS[LG_ROWS.length - 1]?.id ?? 0 }));
  if (ask !== LG_ASK) return;
  LG_ROWS = LG_ROWS.concat(r.rows);
  lgRender(r.more);
}).catch(() => {}));
["#lg-who", "#lg-level", "#lg-hours"].forEach((s) => $(s).addEventListener("change", () => lgSearch().catch((e) => toast(e.message, true))));
let LG_TYPED = 0;
$("#lg-q").addEventListener("input", () => {
  clearTimeout(LG_TYPED);
  LG_TYPED = setTimeout(() => lgSearch().catch((e) => toast(e.message, true)), 300);
});
$("#lg-switch").addEventListener("click", async (e) => {
  if (LG.enabled && !confirm("Switch it off? Messages sent meanwhile are gone for good.")) return;
  const ok = await busy(e.target, () => api("/api/logs/settings", { body: { enabled: !LG.enabled } })).catch(() => null);
  if (ok) await lgState();
});
$("#lg-save").addEventListener("click", async (e) => {
  const ok = await busy(e.target, () => api("/api/logs/settings", { body: { days: Number($("#lg-days").value), max_mb: Number($("#lg-max").value) } })).catch(() => null);
  if (ok) { toast("saved"); await loadLogs(); }
});
$("#lg-gear").addEventListener("click", async (e) => {
  const id = e.target.dataset?.lg;
  if (!id) return;
  const name = LG.gear.find((x) => x.id === id).name;
  const p = await busy(e.target, () => lgPoint(id, true)).catch(() => null);
  if (!p) return;
  if (!confirm(`${name} sends its log here from now on${p.gone.length ? `, and no longer to ${p.gone.join(", ")}` : ""}. ` +
    `${p.unsaved ? `Its config won't be saved: ${LG_WAIT}.` : "Its config is saved once a message has come in."} If none does, the old settings go back.\n\n${p.commands.join("\n") || "It is set up already; this only tries it."}`)) return;
  const r = await busy(e.target, () => lgPoint(id, false)).catch(() => null);
  if (r) lgTell(lgResult(name, r));
  await loadLogs();
});
const LG_WAIT = "it has other changes that aren't saved yet, so check those and press Save to NVRAM for it";
const lgResult = (name, r) => r.ok ? `${name}: done${r.saved ? " and saved" : r.unsaved ? `, not saved: ${LG_WAIT}` : ", but saving its config failed"}.`
  : `${name}: ${r.error}${r.undone ? " The old settings are back." : ""}`;
$("#lg-all").addEventListener("click", async (e) => {
  const todo = LG.gear.filter((x) => !x.off && ["router", "switch", "tc"].includes(x.role));
  if (!confirm(`Point ${todo.length} devices here, and take out every other log server they send to? ` +
    "Each one's config is saved once a message has come in, unless it has other unsaved changes. This takes a few seconds per device.")) return;
  await busy(e.target, async () => {
    const said = todo.map((x) => `${x.name}: waiting`);
    const next = todo.map((x, i) => [x, i]);
    lgTell(said.join("\n"));
    const work = async () => {
      for (let job; (job = next.shift());) {
        const [x, i] = job;
        said[i] = `${x.name}: working…`;
        lgTell(said.join("\n"));
        said[i] = await lgPoint(x.id, false).then((r) => lgResult(x.name, r), (err) => `${x.name}: ${err.message}`);
        lgTell(said.join("\n"));
      }
    };
    await Promise.all([work(), work(), work(), work()]);
  });
  await loadLogs();
});
setInterval(lgTick, 2000);
setInterval(() => { if ($("#tab-logs").classList.contains("active") && !document.hidden && LG) lgState().catch(() => {}); }, 30000);
