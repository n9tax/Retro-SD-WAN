"use strict";
// ---------- dashboard: interface status + traffic ----------
// /api/traffic reads `show interfaces` and derives bit rates from byte
// counter deltas between polls ("live"), falling back to the device's own
// load-interval average ("avg") on the first poll or after a counter reset.
// History accumulates here per interface for the sparklines; the server
// keeps a copy too, so reopening the tab picks the recent past back up.
let TRAFFIC = null;          // last /api/traffic reply
let TR_HIST = {};            // ifname -> [[t, in_bps, out_bps, in drops/s, out drops/s], ...]
let TR_DEV = null;           // device TR_HIST belongs to
let TR_SINCE = 0;            // newest history timestamp we hold
let TR_BUSY = false;
let TR_AT = 0;               // when we last read the device (ms)
let TR_TIMER = null;
let TR_OPEN = null;          // interface with its big chart expanded
let TR_WANT = null;          // port to open once a newly picked device's table arrives
const TR_KEEP = 360;         // samples kept per interface

function fmtBps(v) {
  if (v == null) return "—";
  const units = ["bps", "kbps", "Mbps", "Gbps", "Tbps"];
  let i = 0;
  while (v >= 1000 && i < units.length - 1) { v /= 1000; i++; }
  const n = i === 0 ? Math.round(v) : v < 10 ? v.toFixed(2) : v < 100 ? v.toFixed(1) : Math.round(v);
  return `${n} ${units[i]}`;
}
// dropped packets per second
function fmtPps(v) {
  if (v == null) return "—";
  if (!v) return "0/s";
  if (v >= 1000) return (v / 1000).toFixed(v < 10000 ? 1 : 0) + "k/s";
  return (v < 1 ? v.toFixed(2) : v < 10 ? v.toFixed(1) : Math.round(v)) + "/s";
}
// a big counter, short: 1,234 / 45.6k / 7.8M
function fmtCount(n) {
  if (n == null) return "—";
  return n >= 1e6 ? (n / 1e6).toFixed(n < 1e7 ? 1 : 0) + "M"
    : n >= 1e4 ? (n / 1e3).toFixed(n < 1e5 ? 1 : 0) + "k" : Number(n).toLocaleString();
}
function fmtAgo(sec) {
  if (sec < 90) return Math.round(sec) + " s";
  if (sec < 5400) return Math.round(sec / 60) + " min";
  return (sec / 3600).toFixed(1) + " h";
}

// down-because-nothing's-plugged-in is normal on a switch; down on a port
// that should be up is a fault — they get different colours
function trState(i) {
  if (i.state === "down" && /notconnect|monitoring/.test(i.reason || "")) return "idle";
  return i.state;
}

// a Total Control and the UniFi controller have no IOS interfaces to read
const trHas = () => !["unifi", "tc", "pbx"].includes(deviceRole());

function renderTrafficCards() {
  const t = TRAFFIC && TRAFFIC.device === DEVICE ? TRAFFIC : null;
  if (!t) { $("#tr-cards").innerHTML = ""; return; }
  const card = (k, v, sub = "", cls = "") =>
    `<div class="card ${cls}"><div class="k">${k}</div><div class="v">${v}</div>` +
    (sub ? `<div class="hint" style="margin:2px 0 0">${sub}</div>` : "") + `</div>`;
  const tt = t.totals;
  const dps = (tt.in_dps || 0) + (tt.out_dps || 0), dp = tt.drop_ifaces || [];
  $("#tr-cards").innerHTML =
    card("Ports up", `${tt.phys_up} / ${tt.phys_count}`,
         `${tt.up - tt.phys_up} of ${tt.count - tt.phys_count} logical up`) +
    card("Traffic in", fmtBps(tt.in_bps), "sum of physical ports") +
    card("Traffic out", fmtBps(tt.out_bps), "sum of physical ports") +
    (tt.err_ifaces.length
      ? card("Errors rising", tt.err_ifaces.length, esc(tt.err_ifaces.map(shortIf).join(" ")), "bad")
      : card("Errors rising", "none", "since the last poll")) +
    card("Drops", fmtPps(dps), dp.length ? esc(dp.map(shortIf).join(" ")) : "none since the last poll",
         dps >= 1 ? "warn" : "");
}

function shortIf(n) {
  return String(n).replace("TenGigabitEthernet", "Te").replace("GigabitEthernet", "Gi")
    .replace("FastEthernet", "Fa").replace("Port-channel", "Po").replace("Serial", "Se")
    .replace("Loopback", "Lo").replace("Tunnel", "Tu").replace("Ethernet", "Eth");
}

async function loadTraffic() {
  if (TR_BUSY || !DEVICE || !trHas()) return;
  if (TR_DEV !== DEVICE) {          // new device: start the history over
    TR_DEV = DEVICE; TR_HIST = {}; TR_SINCE = 0; TR_OPEN = TR_WANT; TRAFFIC = null;
    $("#tr-table tbody").innerHTML = `<tr><td colspan="10" class="hint">reading interfaces…</td></tr>`;
  }
  TR_BUSY = true;
  const dev = DEVICE;
  try {
    const d = await api("/api/traffic?since=" + TR_SINCE);
    if (dev !== DEVICE) return;      // device switched while we waited
    for (const [name, pts] of Object.entries(d.history || {})) {
      const h = (TR_HIST[name] ||= []);
      for (const p of pts) if (!h.length || p[0] > h[h.length - 1][0]) h.push(p);
      if (h.length > TR_KEEP) h.splice(0, h.length - TR_KEEP);
      if (pts.length) TR_SINCE = Math.max(TR_SINCE, pts[pts.length - 1][0]);
    }
    if (!TRAFFIC && d.interval_sec &&
        [...$("#tr-interval").options].some((o) => o.value == d.interval_sec))
      $("#tr-interval").value = d.interval_sec;
    TRAFFIC = d;
    TR_AT = Date.now();
    renderTraffic();
    renderTrafficCards();
    if (TR_WANT) {                   // arrived from an alert or a port list: show that port
      TR_WANT = null;
      $("#tr-table tr.tr-row.open")?.scrollIntoView({ block: "center" });
    }
  } catch (e) {
    $("#tr-status").textContent = "couldn't read interfaces: " + e.message;
    throw e;
  } finally {
    TR_BUSY = false;
  }
}

function sparkSvg(hist, w, h, big) {
  if (!hist || hist.length < 2)
    return `<svg width="${w}" height="${h}" class="spark"><text x="4" y="${h / 2 + 4}" class="spark-empty">${big ? "collecting — a line appears after two polls" : "…"}</text></svg>`;
  const t0 = hist[0][0], t1 = hist[hist.length - 1][0];
  const max = Math.max(1, ...hist.map((p) => Math.max(p[1], p[2])));
  const padL = big ? 64 : 1, padB = big ? 18 : 1, padT = big ? 8 : 1;
  const X = (t) => padL + ((t - t0) / Math.max(1, t1 - t0)) * (w - padL - 2);
  const Y = (v) => padT + (1 - v / max) * (h - padT - padB);
  const line = (i) => hist.map((p) => `${X(p[0]).toFixed(1)},${Y(p[i]).toFixed(1)}`).join(" ");
  const area = `${X(t0).toFixed(1)},${Y(0)} ${line(1)} ${X(t1).toFixed(1)},${Y(0)}`;
  let axis = "";
  if (big) {
    axis = `<line x1="${padL}" y1="${Y(max)}" x2="${w}" y2="${Y(max)}" class="spark-grid"/>
      <line x1="${padL}" y1="${Y(max / 2)}" x2="${w}" y2="${Y(max / 2)}" class="spark-grid"/>
      <text x="${padL - 6}" y="${Y(max) + 4}" text-anchor="end" class="spark-axis">${fmtBps(max)}</text>
      <text x="${padL - 6}" y="${Y(max / 2) + 4}" text-anchor="end" class="spark-axis">${fmtBps(max / 2)}</text>
      <text x="${padL - 6}" y="${Y(0) + 4}" text-anchor="end" class="spark-axis">0</text>
      <text x="${padL}" y="${h - 3}" class="spark-axis">${fmtAgo(Date.now() / 1000 - t0)} ago</text>
      <text x="${w - 2}" y="${h - 3}" text-anchor="end" class="spark-axis">now</text>`;
  }
  return `<svg ${big ? `viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="xMinYMin meet"` : `width="${w}" height="${h}"`} class="spark">
    ${axis}<polygon points="${area}" class="spark-in-area"/>
    <polyline points="${line(1)}" class="spark-in"/><polyline points="${line(2)}" class="spark-out"/></svg>`;
}

function utilBar(u) {
  if (u == null) return "";
  const pct = Math.min(100, u * 100);
  const cls = pct >= 80 ? "hot" : pct >= 50 ? "warm" : "";
  return `<div class="ubar" title="${pct.toFixed(1)}% of interface bandwidth"><i class="${cls}" style="width:${Math.max(pct, pct > 0 ? 1.5 : 0)}%"></i></div>`;
}

function renderTraffic() {
  const d = TRAFFIC;
  if (!d) return;
  const q = $("#tr-filter").value.trim().toLowerCase();
  const hide = $("#tr-hide").checked;
  let rows = d.interfaces.filter((i) => {
    const st = trState(i);
    if (hide && (st === "idle" || st === "admin") && i.name !== TR_OPEN) return false;
    if (!q) return true;
    return [i.name, i.short, i.description, i.ip].some((x) => (x || "").toLowerCase().includes(q));
  });
  const sort = $("#tr-sort").value;
  if (sort === "busy")
    rows = [...rows].sort((a, b) => ((b.in_bps || 0) + (b.out_bps || 0)) - ((a.in_bps || 0) + (a.out_bps || 0)));
  else if (sort === "err")
    rows = [...rows].sort((a, b) =>
      (b.in_errors_delta + b.out_errors_delta) - (a.in_errors_delta + a.out_errors_delta) ||
      ((b.in_errors || 0) + (b.out_errors || 0)) - ((a.in_errors || 0) + (a.out_errors || 0)));
  else if (sort === "drops")
    rows = [...rows].sort((a, b) =>
      ((b.in_dps || 0) + (b.out_dps || 0)) - ((a.in_dps || 0) + (a.out_dps || 0)) ||
      ((b.in_drops || 0) + (b.out_drops || 0)) - ((a.in_drops || 0) + (a.out_drops || 0)));
  const hidden = d.interfaces.length - rows.length;
  const live = d.interfaces.some((i) => i.rate_src === "live");
  $("#tr-status").textContent =
    `${d.interfaces.length} interfaces${hidden ? ` (${hidden} hidden)` : ""} · polled ` +
    new Date(d.ts * 1000).toLocaleTimeString() + " · " +
    (live ? `rates from counter deltas${d.source === "snmp" ? " (SNMP)" : ""}`
      : d.source === "snmp" ? "first poll: rates appear with the next poll"
      : "first poll: rates are the device's own average until the next poll");

  const errCell = (i) => {
    const tot = (i.in_errors || 0) + (i.out_errors || 0);
    const rising = i.in_errors_delta + i.out_errors_delta;
    if (!tot) return `<span class="dim">0</span>`;
    return `<span title="input ${i.in_errors ?? "?"} / output ${i.out_errors ?? "?"}">${tot}</span>` +
      (rising ? ` <b class="bad">+${rising}</b>` : "");
  };
  // drops: the device's own counter (since boot, or the last clear
  // counters), like Errors, plus the rate when it climbed since the last poll
  const dropCell = (i) => {
    if (i.in_drops == null && i.out_drops == null)
      return `<span class="dim" title="the device doesn't report drop counters for this interface">—</span>`;
    const tot = (i.in_drops || 0) + (i.out_drops || 0);
    const a = i.in_dps || 0, b = i.out_dps || 0;
    const now = a + b > 0
      ? ` <b class="${a + b >= 1 ? "bad" : "warnc"}" title="since the last poll: ${fmtPps(a)} in, ${fmtPps(b)} out">+${fmtPps(a + b)}</b>` : "";
    if (!tot && !now) return `<span class="dim">0</span>`;
    return `<span title="counted by the device (since boot or the last clear counters): ${Number(i.in_drops || 0).toLocaleString()} in / ${Number(i.out_drops || 0).toLocaleString()} out">${fmtCount(tot)}</span>${now}`;
  };
  let html = "";
  for (const i of rows) {
    const st = trState(i);
    const hist = TR_HIST[i.name];
    const rate = (v, u) => `<div class="rate${i.rate_src === "avg" ? " avg" : ""}" title="${i.rate_src === "avg" ? "device average (" + (i.avg_window || "load-interval") + ")" : "live, from counters"}">${fmtBps(v)}</div>${utilBar(u)}`;
    html += `<tr class="tr-row st-${st}${i.name === TR_OPEN ? " open" : ""}" data-if="${esc(i.name)}">
      <td><span class="dot ${st}" title="${esc(i.status)}, protocol ${esc(i.protocol)}${i.reason ? " (" + esc(i.reason) + ")" : ""}"></span></td>
      <td>${esc(i.short || i.name)}</td>
      <td class="desc">${esc(i.description)}</td>
      <td>${esc(i.ip || "")}</td>
      <td class="dim">${esc(i.speed || (i.bw_kbps ? fmtBps(i.bw_kbps * 1000) : ""))}</td>
      <td class="num">${rate(i.in_bps, i.util_in)}</td>
      <td class="num">${rate(i.out_bps, i.util_out)}</td>
      <td>${sparkSvg(hist, 150, 28, false)}</td>
      <td class="num">${errCell(i)}</td>
      <td class="num">${dropCell(i)}</td></tr>`;
    if (i.name === TR_OPEN) {
      const c = (v) => v == null ? "—" : Number(v).toLocaleString();
      html += `<tr class="tr-detail"><td colspan="10">
        <div class="tr-detail-grid">
          <div><div class="if-chart"></div><div class="if-drops"></div></div>
          <table class="kv">
            <tr><th>State</th><td>${esc(i.status)} / protocol ${esc(i.protocol)}${i.reason ? " (" + esc(i.reason) + ")" : ""}</td></tr>
            <tr><th>Bandwidth</th><td>${i.bw_kbps ? fmtBps(i.bw_kbps * 1000) : "—"}${i.duplex ? " · " + esc(i.duplex) + "-duplex" : ""}</td></tr>
            ${i.avg_window ? `<tr><th>Device avg</th><td>${fmtBps(i.avg_in_bps)} in · ${fmtBps(i.avg_out_bps)} out (${esc(i.avg_window)})</td></tr>` : ""}
            <tr><th>Bytes</th><td>${c(i.in_bytes)} in · ${c(i.out_bytes)} out</td></tr>
            <tr><th>Packets</th><td>${c(i.in_pkts)} in · ${c(i.out_pkts)} out</td></tr>
            <tr><th>Errors</th><td>${c(i.in_errors)} in · ${c(i.out_errors)} out</td></tr>
            <tr><th>Drops</th><td>${c(i.in_drops)} in · ${c(i.out_drops)} out${i.in_dps != null || i.out_dps != null ? ` <span class="dim">(now ${fmtPps(i.in_dps)} in · ${fmtPps(i.out_dps)} out)</span>` : ""}</td></tr>
          </table>
        </div></td></tr>`;
    }
  }
  $("#tr-table tbody").innerHTML = html ||
    `<tr><td colspan="10" class="hint">no interfaces match${hide ? " — untick “hide unused” to see down ports" : ""}</td></tr>`;
  if (TR_OPEN && $("#tr-table .if-chart"))
    drawChart($("#tr-table .if-chart"), "iface", ["live", "6h", "24h", "7d", "30d", "1y"], "live",
              () => TR_HIST[TR_OPEN], `device=${encodeURIComponent(DEVICE)}&if=${encodeURIComponent(TR_OPEN)}`,
              "no stored history for this port yet");
  if (TR_OPEN && $("#tr-table .if-drops"))
    drawChart($("#tr-table .if-drops"), "iface", ["live", "6h", "24h", "7d", "30d", "1y"], "live",
              () => TR_HIST[TR_OPEN], `device=${encodeURIComponent(DEVICE)}&if=${encodeURIComponent(TR_OPEN)}`,
              "no dropped-packet history for this port yet", { drops: true });
  $$("#tr-table tr.tr-row").forEach((tr) =>
    tr.addEventListener("click", () => {
      TR_OPEN = TR_OPEN === tr.dataset.if ? null : tr.dataset.if;
      renderTraffic();
    }));
}

// Only the device on screen is read, and only while the dashboard is open.
function trSchedule() {
  clearTimeout(TR_TIMER);
  const secs = Number($("#tr-interval").value) || 30;
  TR_TIMER = setTimeout(async () => {
    if ($("#tab-dashboard").classList.contains("active") && !document.hidden &&
        $("#tr-live").checked) {
      await loadTraffic().catch(() => {});
      renderCharts();
      loadAlerts().catch(() => {});
    }
    trSchedule();
  }, secs * 1000);
}
$("#tr-refresh").addEventListener("click", (e) => busy(e.target, async () => {
  await loadTraffic();
  renderCharts();
}));
$("#tr-interval").addEventListener("change", trSchedule);
["#tr-filter", "#tr-hide", "#tr-sort"].forEach((s) =>
  $(s).addEventListener(s === "#tr-filter" ? "input" : "change", renderTraffic));

// ----- time-range charts: live (in memory) or stored history -----
const CHART_SEL = (() => {       // chosen range per chart, remembered per browser
  try { return JSON.parse(localStorage.getItem("retro_chart_ranges")) || {}; } catch { return {}; }
})();
const CHART_CACHE = {};

function rangeBar(key, ranges, dflt) {
  const cur = CHART_SEL[key] || dflt;
  return `<span class="range-bar" data-chart="${key}">${ranges.map((r) =>
    `<button class="small${r === cur ? " on" : ""}" data-range="${r}">${r}</button>`).join("")}</span>`;
}
document.addEventListener("click", (e) => {
  const b = e.target.closest(".range-bar [data-range]");
  if (!b) return;
  e.stopPropagation();
  CHART_SEL[b.closest(".range-bar").dataset.chart] = b.dataset.range;
  try { localStorage.setItem("retro_chart_ranges", JSON.stringify(CHART_SEL)); } catch {}
  renderCharts();
  renderTraffic();
});

function fmtTick(t, span) {
  const d = new Date(t * 1000);
  if (span <= 36 * 3600) return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (span <= 8 * 86400) return d.toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });
  return d.toLocaleDateString([], { month: "short", day: "numeric" });
}

// points [[t, in, out, inPeak?, outPeak?]] over a fixed window [start, end];
// the line breaks where samples are missing instead of bridging an outage.
// o.fmt formats the axis (bits/s by default), o.cls tags the svg
function histSvg(pts, start, end, o = {}) {
  const fmt = o.fmt || fmtBps;
  const w = 900, h = o.h || 170, padL = 64, padB = 18, padT = 8;
  // a single bucket (the first 5 minutes of history, say) still gets drawn
  if (pts && pts.length === 1 && !o.live)
    pts = [pts[0], [pts[0][0] + (o.step || 60), ...pts[0].slice(1)]];
  if (!pts || pts.length < 2)
    return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="xMinYMin meet" class="spark ${o.cls || ""}">
      <text x="${w / 2}" y="${h / 2}" text-anchor="middle" class="spark-empty">${esc(o.empty || "no data for this period yet")}</text></svg>`;
  const peaks = o.peaks && pts[0].length > 3;
  const max = Math.max(o.floor ?? 1, ...pts.flatMap((p) => peaks ? [p[1], p[2], p[3], p[4]] : [p[1], p[2]]));
  const X = (t) => padL + ((t - start) / Math.max(1, end - start)) * (w - padL - 4);
  const Y = (v) => padT + (1 - v / max) * (h - padT - padB);
  const steps = pts.slice(1).map((p, i) => p[0] - pts[i][0]).sort((a, b) => a - b);
  const gap = (o.step || steps[Math.floor(steps.length / 2)] || 60) * 3.5;
  const path = (k) => pts.map((p, i) =>
    `${i && p[0] - pts[i - 1][0] <= gap ? "L" : "M"}${X(p[0]).toFixed(1)},${Y(p[k]).toFixed(1)}`).join("");
  const span = end - start;
  const ticks = [start, start + span / 2, end];
  return `<svg viewBox="0 0 ${w} ${h}" width="100%" height="${h}" preserveAspectRatio="xMinYMin meet" class="spark ${o.cls || ""}">
    <line x1="${padL}" y1="${Y(max)}" x2="${w}" y2="${Y(max)}" class="spark-grid"/>
    <line x1="${padL}" y1="${Y(max / 2)}" x2="${w}" y2="${Y(max / 2)}" class="spark-grid"/>
    <text x="${padL - 6}" y="${Y(max) + 4}" text-anchor="end" class="spark-axis">${fmt(max)}</text>
    <text x="${padL - 6}" y="${Y(max / 2) + 4}" text-anchor="end" class="spark-axis">${fmt(max / 2)}</text>
    <text x="${padL - 6}" y="${Y(0) + 4}" text-anchor="end" class="spark-axis">0</text>
    ${ticks.map((t, i) => `<text x="${X(t)}" y="${h - 3}" text-anchor="${["start", "middle", "end"][i]}" class="spark-axis">${
      i === 2 && o.live ? "now" : fmtTick(t, span)}</text>`).join("")}
    ${peaks ? `<path d="${path(3)}" class="spark-in peak"/><path d="${path(4)}" class="spark-out peak"/>` : ""}
    <path d="${path(1)}" class="spark-in"/><path d="${path(2)}" class="spark-out"/></svg>`;
}

// draw one chart into `el`. live(): in-memory points; query: /api/history
// parameters. Stored ranges are cached for a minute per chart.
// opt.drops: dropped packets/s instead of traffic — live points carry them
// in columns 3-4, stored ones come from metric=drops. A drops chart shares
// its traffic chart's key, so one range button moves both.
async function drawChart(el, key, ranges, dflt, live, query, empty, opt = {}) {
  if (!el) return;
  const range = ranges.includes(CHART_SEL[key]) ? CHART_SEL[key] : dflt;
  const bar = rangeBar(key, ranges, range);
  const dr = !!opt.drops;
  const look = dr ? { fmt: fmtPps, cls: "drops", floor: 0.1, h: 120 } : {};
  const legend = (extra) => dr
    ? `<div class="legend"><span><i class="sw" style="background:var(--accent)"></i>dropped in</span>
    <span><i class="sw" style="background:var(--red)"></i>dropped out</span><span class="dim">packets per second</span>${extra}</div>`
    : `<div class="legend"><span><i class="sw" style="background:var(--green)"></i>in</span>
    <span><i class="sw" style="background:var(--pri)"></i>out</span>${extra}</div>`;
  if (range === "live") {
    let pts = live() || [];
    if (dr) pts = pts.map((p) => [p[0], p[3] || 0, p[4] || 0]);
    const end = Date.now() / 1000, start = pts.length ? Math.min(pts[0][0], end - 300) : end - 600;
    el.innerHTML = bar + histSvg(pts, start, end, { ...look, live: true, empty: "collecting — a line appears after two polls" })
      + legend(`<span class="dim">${pts.length} live samples</span>`);
    return;
  }
  const q = dr ? query + "&metric=drops" : query;
  const ck = `${key}|${range}|${q}`;
  let c = CHART_CACHE[ck];
  if (!c || Date.now() - c.at > 55000) {
    try {
      c = CHART_CACHE[ck] = { at: Date.now(), d: await api(`/api/history?${q}&range=${range}`) };
    } catch (e) {
      el.innerHTML = bar + `<p class="hint">history unavailable: ${esc(e.message)}</p>`;
      return;
    }
  }
  if (!el.isConnected) return;
  const d = c.d, peaks = d.step >= 300;
  el.innerHTML = bar + histSvg(d.points, d.start, d.end, { ...look, step: d.step, peaks, empty })
    + legend(`${peaks ? `<span class="dim">dashed: peaks</span>` : ""}<span class="dim">${d.step >= 3600 ? d.step / 3600 + " h" : d.step >= 60 ? d.step / 60 + " min" : d.step + " s"} steps</span>`);
}

// the device's physical ports summed, from the in-memory sparkline data
function liveDeviceTotal() {
  if (!TRAFFIC) return [];
  const phys = new Set(TRAFFIC.interfaces.filter((i) => !i.logical).map((i) => i.name));
  const sum = new Map();
  for (const [name, pts] of Object.entries(TR_HIST)) {
    if (!phys.has(name)) continue;
    for (const [t, a, b, c, d] of pts) {
      const s = sum.get(t) || [t, 0, 0, 0, 0];
      s[1] += a; s[2] += b; s[3] += c || 0; s[4] += d || 0;
      sum.set(t, s);
    }
  }
  return [...sum.values()].sort((a, b) => a[0] - b[0]);
}

function renderCharts() {
  if (!trHas()) return;
  const q = `device=${encodeURIComponent(DEVICE)}`, ranges = ["live", "6h", "24h", "7d", "30d", "1y"];
  const none = "no stored history yet — it needs an SNMP community on this device (Devices tab)";
  drawChart($("#tr-chart"), "device", ranges, "live", liveDeviceTotal, q, none);
  drawChart($("#tr-drops"), "device", ranges, "live", liveDeviceTotal, q, none, { drops: true });
}

// ---------- what needs attention, on every device ----------
// /api/monitoring only repeats what the last polls found, so asking is free.
let MON = null;
const HEALTH_TEXT = { ok: "healthy", warn: "warning", bad: "problem", down: "unreachable",
                      polling: "being read", unknown: "not read yet" };
function hdot(h, title) {
  return `<span class="hdot h-${h}" title="${esc(title ?? HEALTH_TEXT[h] ?? h)}"></span>`;
}
async function loadAlerts() {
  MON = await api("/api/monitoring");
  const out = [];
  for (const d of MON.devices) {
    if (d.health === "down")
      out.push({ dev: d, sev: "bad", if: "", text: "unreachable — " + (d.error || "no answer") });
    for (const a of d.alerts) out.push({ dev: d, ...a });
  }
  out.sort((a, b) => (a.sev === "bad" ? 0 : 1) - (b.sev === "bad" ? 0 : 1));
  $("#al-panel").hidden = !out.length;
  $("#al-count").textContent = out.length ? `${out.length}` : "";
  $("#al-list").innerHTML = out.map((a, i) =>
    `<button class="alert-row" data-al="${i}">${hdot(a.sev === "bad" ? "bad" : "warn")}
      <b>${esc(a.dev.name)}</b><span class="mono">${esc(a.if ? shortIf(a.if) : "")}</span>
      <span>${esc(a.text)}</span></button>`).join("");
  $$("#al-list [data-al]").forEach((b) => b.addEventListener("click", () => {
    const a = out[Number(b.dataset.al)];
    openPort(a.dev.id, a.if);
  }));
}

// show one port's charts, switching device first when it's on another one
function openPort(dev, ifname) {
  if (dev === DEVICE && TRAFFIC) {
    if (!ifname) return;
    TR_OPEN = ifname;
    renderTraffic();
    $("#tr-table tr.tr-row.open")?.scrollIntoView({ block: "center" });
    return;
  }
  TR_WANT = ifname || null;
  DEVICE = dev;
  $("#device-select").value = dev;
  $("#device-select").dispatchEvent(new Event("change"));
}

// opening the dashboard: read the device once, unless it was just read
async function loadTrafficPanel() {
  $("#tr-panel").hidden = !trHas();
  loadAlerts().catch(() => {});
  if (!trHas()) return;
  renderTrafficCards();
  if (TR_DEV !== DEVICE || TR_WANT || Date.now() - TR_AT > 5000) await loadTraffic().catch(() => {});
  renderCharts();
}
