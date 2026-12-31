"use strict";
const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];

// ---------- helpers ----------
function toast(msg, isErr = false) {
  const d = document.createElement("div");
  d.className = "toast-msg" + (isErr ? " err" : "");
  d.textContent = msg;
  $("#toast").appendChild(d);
  setTimeout(() => d.remove(), isErr ? 8000 : 3500);
}

function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

async function api(path, opts = {}) {
  if (opts.body !== undefined) {
    opts.method = opts.method || "POST";
    opts.headers = { "Content-Type": "application/json" };
    if (DEVICE && opts.body.device === undefined) opts.body.device = DEVICE;
    opts.body = JSON.stringify(opts.body);
  } else if (DEVICE && path.startsWith("/api/")) {
    path += (path.includes("?") ? "&" : "?") + "device=" + encodeURIComponent(DEVICE);
  }
  const r = await fetch(path, opts);
  const ct = r.headers.get("content-type") || "";
  const data = ct.includes("json") ? await r.json() : await r.text();
  if (r.status === 401 && data.login) {    // signed out: sign in, come back to this tab
    try { sessionStorage.setItem("retro_hash", location.hash); } catch {}
    location.href = "/login.html?next=" + encodeURIComponent(location.pathname);
    throw new Error("sign in first");
  }
  if (!r.ok) throw new Error(data.error || r.statusText);
  return data;
}

async function busy(btn, fn) {
  const old = btn.textContent;
  btn.disabled = true;
  btn.textContent = "working…";
  try { return await fn(); }
  catch (e) { toast(e.message, true); throw e; }
  finally { btn.disabled = false; btn.textContent = old; }
}

// ---------- tabs ----------
// the initials and the server badge top right open a page like the tabs do
const TAB_BUTTONS = "#tabs button, #btn-avatar, #twin-badge";
const activeTab = () => $$(TAB_BUTTONS).find((b) => b.classList.contains("active"))?.dataset.tab;
$$(TAB_BUTTONS).forEach((b) =>
  b.addEventListener("click", () => {
    $$(TAB_BUTTONS).forEach((x) => x.classList.remove("active"));
    $$(".tab").forEach((x) => x.classList.remove("active"));
    b.classList.add("active");
    $("#tab-" + b.dataset.tab).classList.add("active");
    history.replaceState(null, "", "#" + b.dataset.tab);      // a tab can be bookmarked
    const load = TAB_LOADERS[b.dataset.tab];
    if (load) load().catch((e) => toast(e.message, true))
      .then(() => b.dataset.tab !== "dashboard" && loadState()).catch(() => {});   // the online badge
  })
);

// ---------- global state ----------
let OPTIONS = { ds0_signaling: [], pri_switch_types: [] };
let CONTROLLER = null;       // parsed controller from /api/t1
let ALLOCS = [];             // editable allocation list
let VOICE_PORT_NAMES = [];
let EDITING_PEER = null;
let DEVICE = null;           // active device id
let DEVICES = [];            // roster from /api/devices
let ETH_IFACES = [];
let EDITING_IFACE = null;
let SW_PORTS = [];

// ---------- device selector ----------
function deviceRole() {
  const d = DEVICES.find((x) => x.id === DEVICE);
  return d ? d.role : "router";
}

async function loadDevices() {
  const d = await api("/api/devices");
  const inUse = d.devices.filter((x) => !x.off), was = DEVICE;
  DEVICES = inUse.length ? inUse : d.devices;  // deactivated gear is on the Devices tab only
  if (!DEVICE || !DEVICES.some((x) => x.id === DEVICE))
    DEVICE = DEVICES.length ? DEVICES[0].id : null;
  const list = DEVICES.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}</option>`).join("");
  const sel = $("#device-select");
  if (sel.dataset.list !== list) {             // redrawing would close it under someone's mouse
    sel.innerHTML = list;
    sel.dataset.list = list;
  }
  sel.value = DEVICE;
  showAvatar(d.user);
  if (was && was !== DEVICE && activeTab() !== "settings") sel.dispatchEvent(new Event("change"));
  else {
    applyRoleTabs();
    if (was && was !== DEVICE) {               // not the tab itself: somebody may be typing there
      T1_SELECTED = CONSOLE_PROMPT = null;
      loadState().catch(() => {});
    }
  }
}

function applyRoleTabs() {
  const role = deviceRole();
  let activeHidden = false;
  $$("#tabs button").forEach((b) => {
    const roles = (b.dataset.roles || "router,switch").split(",");
    const show = roles.includes(role);
    b.style.display = show ? "" : "none";
    if (!show && b.classList.contains("active")) activeHidden = true;
  });
  if (activeHidden)
    $$("#tabs button").find((b) => b.style.display !== "none")?.click();
  // NVRAM/refresh are Cisco concepts; the controller has neither
  const cisco = role !== "unifi" && role !== "pbx";
  $("#btn-refresh").disabled = !cisco || role === "tc";
  $("#btn-save").disabled = !cisco || $("#btn-save").textContent === "working…";
  $("#btn-save").title = role === "tc" ? "HiPer ARC save all + NMC save to NVRAM"
    : cisco ? "write memory" : role === "pbx" ? "the phone system keeps every change by itself"
    : "the UniFi controller persists its own config";
}

$("#device-select").addEventListener("change", async (e) => {
  DEVICE = e.target.value;
  T1_SELECTED = null;   // don't carry a controller choice across devices
  CONSOLE_PROMPT = null;
  applyRoleTabs();
  await loadState().catch((err) => toast(err.message, true));
  const active = activeTab();
  if (TAB_LOADERS[active]) TAB_LOADERS[active]().catch((err) => toast(err.message, true));
});

// ---------- dashboard / status ----------
async function loadState() {
  const s = await api("/api/state");
  OPTIONS = s.options || OPTIONS;
  $("#conn-badge").className = "badge " + (s.connected ? "on" : "off");
  $("#conn-badge").textContent = s.connected ? "online" : "offline";
  $("#router-line").textContent = s.connected
    ? `${s.hostname || "?"} — ${s.transport}`
    : `disconnected${s.last_error ? " — " + s.last_error : ""}`;
  if (!CONSOLE_PROMPT) $("#console-prompt").textContent = (s.hostname || "router") + "#";

  const cards = [];
  if (s.summary) {
    cards.push(["Hostname", s.summary.hostname]);
    if (s.role === "switch") {
      cards.push(["Interfaces", s.summary.interfaces]);
    } else {
      cards.push(["Dial peers", s.summary.dial_peers]);
      cards.push(["Voice ports", s.summary.voice_ports]);
      cards.push(["T1 controllers", s.summary.controllers]);
      cards.push(["ISDN switch-type", s.summary.isdn_switch_type || "—"]);
    }
  }
  $("#dash-cards").innerHTML = cards
    .map(([k, v]) => `<div class="card"><div class="k">${k}</div><div class="v">${esc(v)}</div></div>`)
    .join("");
  $("#dash-version").textContent =
    (s.version || "no version info yet — hit Refresh") +
    (s.uptime ? "\n" + s.uptime : "") +
    (s.last_refresh
      ? `\n\nconfig last read: ${new Date(s.last_refresh * 1000).toLocaleString()}`
      : "\n\nconfig not read yet — hit Refresh");
  return s;
}

$("#btn-refresh").addEventListener("click", (e) =>
  busy(e.target, async () => {
    await api("/api/refresh", { body: {} });
    toast("running-config re-read from router");
    await loadState();
    const active = activeTab();
    if (TAB_LOADERS[active]) await TAB_LOADERS[active]();
  })
);

$("#btn-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if (deviceRole() === "tc") toast("saving… the chassis takes about a minute");
    const r = await api("/api/save", { body: {} });
    toast(r.ok ? "configuration saved to NVRAM" : "NOT saved: " + (r.error || "the device refused"), !r.ok);
  })
);

// ---------- T1 ----------
function allocColor(type) { return { pri: "pri", ds0: "ds0", data: "data" }[type] || ""; }

function parseSlots(spec) {
  const out = new Set();
  for (const part of String(spec).split(",")) {
    const p = part.trim();
    if (!p) continue;
    if (p.includes("-")) {
      const [a, b] = p.split("-").map(Number);
      for (let i = a; i <= b; i++) out.add(i);
    } else out.add(Number(p));
  }
  return [...out].filter((n) => n >= 1 && n <= 24).sort((a, b) => a - b);
}

function renderSlotGrid() {
  const owner = {};
  for (const a of ALLOCS)
    for (const s of parseSlots(a.timeslots)) owner[s] = a;
  let html = "";
  for (let i = 1; i <= 24; i++) {
    const a = owner[i];
    const cls = a ? allocColor(a.type) : "";
    const dchan = a && a.type === "pri" && i === 24 ? " dchan" : "";
    const label = a
      ? a.type === "pri" ? (i === 24 ? "D" : "B")
        : a.type === "ds0" ? "V" + a.id
        : "S" + a.id
      : "";
    html += `<div class="slot ${cls}${dchan}" title="timeslot ${i}${a ? " — " + a.type : " — unused"}">${i}<small>${label}</small></div>`;
  }
  $("#t1-grid").innerHTML = html;
}

function allocRow(a, idx) {
  const div = document.createElement("div");
  div.className = "alloc " + allocColor(a.type);
  const ts = `<label>Timeslots <input data-f="timeslots" value="${a.timeslots || ""}" style="width:8em"></label>`;
  let mid = "";
  if (a.type === "pri") {
    const stOpts = OPTIONS.pri_switch_types
      .map((t) => `<option ${t === a.switch_type ? "selected" : ""}>${t}</option>`).join("");
    mid = `${ts}
      <label>Switch type <select data-f="switch_type">${stOpts}</select></label>
      <label>Emulate <select data-f="protocol_emulate">
        <option value="" ${!a.protocol_emulate ? "selected" : ""}>user (default)</option>
        <option value="network" ${a.protocol_emulate === "network" ? "selected" : ""}>network (be the CO)</option>
      </select></label>
      <label>D-chan IP <input data-f="ip_addr" value="${a.ip?.address || ""}" placeholder="optional" style="width:9em"></label>
      <label>Mask <input data-f="ip_mask" value="${a.ip?.mask || ""}" placeholder="255.255.255.0" style="width:9em"></label>
      <label>Trunk group <input data-f="trunk_group" value="${a.trunk_group ?? ""}" style="width:4em"></label>`;
  } else if (a.type === "ds0") {
    const sigOpts = OPTIONS.ds0_signaling
      .map((t) => `<option ${t === a.signaling ? "selected" : ""}>${t}</option>`).join("");
    mid = `<label>Group # <input data-f="id" type="number" min="0" max="23" value="${a.id ?? ""}" style="width:4em"></label>
      ${ts}
      <label>Signaling <select data-f="signaling">${sigOpts}</select></label>`;
  } else {
    mid = `<label>Group # <input data-f="id" type="number" min="0" max="23" value="${a.id ?? ""}" style="width:4em"></label>
      ${ts}
      <label>Encap <select data-f="encapsulation">
        <option ${a.encapsulation === "ppp" ? "selected" : ""}>ppp</option>
        <option ${a.encapsulation === "hdlc" ? "selected" : ""}>hdlc</option>
      </select></label>
      <label>Speed <select data-f="speed">
        <option ${a.speed == 64 ? "selected" : ""}>64</option>
        <option ${a.speed == 56 ? "selected" : ""}>56</option>
      </select></label>
      <label>IP <input data-f="ip_addr" value="${a.ip?.address || ""}" placeholder="optional" style="width:9em"></label>
      <label>Mask <input data-f="ip_mask" value="${a.ip?.mask || ""}" placeholder="255.255.255.0" style="width:9em"></label>
      <label>or unnumbered from <input data-f="ip_unnumbered" value="${a.ip_unnumbered || ""}" placeholder="Loopback1" style="width:8em"></label>`;
  }
  div.innerHTML = `<span class="tag">${a.type.toUpperCase()}</span>${mid}
    <button class="del danger small">remove</button>`;
  div.querySelectorAll("[data-f]").forEach((inp) =>
    inp.addEventListener("input", () => {
      const f = inp.dataset.f;
      if (f === "ip_addr") { a.ip = a.ip || {}; a.ip.address = inp.value.trim(); }
      else if (f === "ip_mask") { a.ip = a.ip || {}; a.ip.mask = inp.value.trim(); }
      else a[f] = inp.value.trim();
      renderSlotGrid();
    })
  );
  div.querySelector(".del").addEventListener("click", () => {
    ALLOCS.splice(idx, 1);
    renderAllocs();
  });
  return div;
}

function renderAllocs() {
  const list = $("#alloc-list");
  list.innerHTML = "";
  ALLOCS.forEach((a, i) => list.appendChild(allocRow(a, i)));
  renderSlotGrid();
}

function freeSlots() {
  const used = new Set();
  for (const a of ALLOCS) parseSlots(a.timeslots).forEach((s) => used.add(s));
  return [...Array(24).keys()].map((i) => i + 1).filter((s) => !used.has(s));
}
function nextGroupId() {
  const used = new Set(ALLOCS.filter((a) => a.id !== undefined && a.id !== "").map((a) => Number(a.id)));
  for (let i = 0; i < 24; i++) if (!used.has(i) && i !== 23) return i;
  return 0;
}
function slotsToSpec(slots) {
  if (!slots.length) return "";
  const parts = [];
  let i = 0;
  while (i < slots.length) {
    let j = i;
    while (j + 1 < slots.length && slots[j + 1] === slots[j] + 1) j++;
    parts.push(i === j ? String(slots[i]) : slots[i] + "-" + slots[j]);
    i = j + 1;
  }
  return parts.join(",");
}

$("#alloc-add-pri").addEventListener("click", () => {
  if (ALLOCS.some((a) => a.type === "pri")) return toast("only one PRI per controller", true);
  const free = freeSlots();
  if (!free.includes(24)) return toast("timeslot 24 is taken — free it up for the PRI D-channel", true);
  ALLOCS.push({ type: "pri", timeslots: slotsToSpec(free), switch_type: "primary-ni",
                protocol_emulate: "", incoming_voice: true });
  renderAllocs();
});
$("#alloc-add-ds0").addEventListener("click", () => {
  ALLOCS.push({ type: "ds0", id: nextGroupId(), timeslots: slotsToSpec(freeSlots()),
                signaling: "e&m-wink-start" });
  renderAllocs();
});
$("#alloc-add-data").addEventListener("click", () => {
  ALLOCS.push({ type: "data", id: nextGroupId(), timeslots: slotsToSpec(freeSlots()),
                encapsulation: "ppp", speed: 64 });
  renderAllocs();
});

function desiredT1() {
  const allocations = ALLOCS.map((a) => {
    const out = { ...a };
    if (out.ip && !out.ip.address) delete out.ip;
    if (out.id !== undefined && out.id !== "") out.id = Number(out.id);
    return out;
  });
  return {
    controller: CONTROLLER.id,
    framing: $("#t1-framing").value,
    linecode: $("#t1-linecode").value,
    clock_source: $("#t1-clock").value,
    cablelength: $("#t1-cable").value || null,
    allocations,
  };
}

let T1_DATA = null, T1_SELECTED = null;
async function loadT1(keepOutput) {
  const d = await api("/api/t1");
  T1_DATA = d;
  const dev = DEVICES.find((x) => x.id === DEVICE);
  $("#t1-dev").textContent = "on " + (dev ? dev.name : DEVICE);
  const sel = $("#t1-ctrl-select");
  sel.innerHTML = d.controllers.map((c) =>
    `<option value="${c.id}" ${c.id === T1_SELECTED ? "selected" : ""}>${c.id}</option>`).join("");
  CONTROLLER = d.controllers.find((c) => c.id === T1_SELECTED) || d.controllers[0];
  if (!CONTROLLER) { $("#t1-dev").textContent = "(no T1 controllers on this device)"; return; }
  T1_SELECTED = CONTROLLER.id;
  sel.value = CONTROLLER.id;
  $("#t1-framing").value = CONTROLLER.framing || "esf";
  $("#t1-linecode").value = CONTROLLER.linecode || "b8zs";
  $("#t1-clock").value = CONTROLLER.clock_source || "line";
  $("#t1-cable").value = CONTROLLER.cablelength || "";

  ALLOCS = [];
  if (CONTROLLER.pri_group) {
    const dchan = CONTROLLER.serial_interfaces?.["23"] || {};
    ALLOCS.push({
      type: "pri", timeslots: CONTROLLER.pri_group.timeslots,
      switch_type: dchan.isdn_switch_type || d.isdn_switch_type || "primary-ni",
      protocol_emulate: dchan.isdn_protocol_emulate || "",
      incoming_voice: true,
      trunk_group: dchan.trunk_group || "",
      ip: dchan.ip && dchan.ip.address !== "dhcp" ? dchan.ip : undefined,
    });
  }
  for (const g of CONTROLLER.ds0_groups)
    ALLOCS.push({ type: "ds0", id: g.id, timeslots: g.timeslots, signaling: g.signaling });
  for (const g of CONTROLLER.channel_groups) {
    const iface = CONTROLLER.serial_interfaces?.[String(g.id)] || {};
    ALLOCS.push({ type: "data", id: g.id, timeslots: g.timeslots, speed: g.speed,
                  encapsulation: iface.encapsulation || "ppp",
                  ip: iface.ip || undefined, ip_unnumbered: iface.ip_unnumbered || "",
                  description: iface.description });
  }
  renderAllocs();
  if (!keepOutput) $("#t1-preview-out").hidden = true;
}
$("#t1-ctrl-select").addEventListener("change", (e) => {
  T1_SELECTED = e.target.value;
  loadT1().catch((err) => toast(err.message, true));
});

$("#t1-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/t1/preview", { body: desiredT1() });
    const out = $("#t1-preview-out");
    out.hidden = false;
    out.textContent =
      (r.warnings.length ? "! " + r.warnings.join("\n! ") + "\n\n" : "") +
      r.commands.join("\n");
  })
);

$("#t1-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if (!confirm("Apply this T1 layout to the router now?\nCalls in progress on this span will drop.")) return;
    const r = await api("/api/t1/apply", { body: desiredT1() });
    await loadT1(true);
    const out = $("#t1-preview-out");
    out.hidden = false;
    out.textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length
        ? "ERRORS — the router rejected these commands:\n" +
          r.errors.map((x) => "  " + x.command + "\n    " + x.output).join("\n")
        : "✓ applied cleanly");
    toast(r.errors.length ? "applied with errors — details below the Apply button" : "T1 layout applied",
          !!r.errors.length);
    out.scrollIntoView({ behavior: "smooth", block: "nearest" });
  })
);

// ---------- dial peers ----------
function peerRow(p) {
  const flags = [];
  if (p.direct_inward_dial) flags.push("DID");
  if (p.incoming_called_number) flags.push("in:" + p.incoming_called_number);
  if (p.forward_digits) flags.push("fwd:" + p.forward_digits);
  if (p.codec || p.voice_class_codec) flags.push(p.codec || "vc-codec " + p.voice_class_codec);
  if (p.shutdown) flags.push("SHUT");
  return `<tr>
    <td>${p.tag}</td><td>${p.kind}</td>
    <td>${p.destination_pattern || ""}</td>
    <td>${p.port || p.session_target || ""}</td>
    <td>${p.description || ""}</td>
    <td>${flags.map((f) => `<span class="flag">${f}</span>`).join("")}</td>
    <td>
      <button class="small" data-edit="${p.tag}">edit</button>
      <button class="small" data-copy="${p.tag}" title="new peer pre-filled from this one">copy</button>
      <button class="small danger" data-del="${p.tag}">del</button>
    </td></tr>`;
}

let PEERS = [];
async function loadPeers() {
  const d = await api("/api/dialpeers");
  PEERS = d.dial_peers;
  VOICE_PORT_NAMES = d.voice_ports;
  renderPeerTable();
  loadDialPlan().catch(() => {});
  loadSipTrunk().catch(() => {});
}

// ---------- call-path tracer ----------
$("#trace-go").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const body = {};
    const num = $("#trace-num").value.trim();
    const a = $("#trace-a").value.trim(), b = $("#trace-b").value.trim();
    if (a && b) { body.range_start = a; body.range_end = b; }
    else if (num) { body.number = num; }
    else return toast("enter a number or a range", true);
    const r = await api("/api/dialpeers/trace", { body });
    $("#trace-out").innerHTML = r.results.map((res) => {
      const badge = res.no_match
        ? `<span class="trace-badge bad">no match — call fails</span>`
        : `<span class="trace-badge ok">→ ${res.hop || "?"}</span>`;
      const hops = res.peers.map((p) => `
        <div class="trace-hop ${p.is_winner ? "win" : ""}">
          <span class="tag">peer ${p.tag}</span>
          <span class="pat">${p.pattern || ""}</span>
          <span>${p.hop}</span>
          ${p.preference ? `<span class="tag">pref ${p.preference}</span>` : ""}
          ${p.huntstop ? `<span class="tag">huntstop</span>` : ""}
          ${p.description ? `<span class="tag">${p.description}</span>` : ""}
        </div>`).join("") ||
        `<div class="trace-hop trace-none">no dial peer matches — call gets busy/reorder</div>`;
      return `<div class="trace-num"><div class="th"><b>${res.number}</b>${badge}</div>${hops}</div>`;
    }).join("");
  })
);

// ---------- dial plan ----------
async function loadDialPlan() {
  const d = await api("/api/dialplan");
  $("#dp-trunk").innerHTML = d.trunk_ports.map((t) =>
    `<option ${t === d.plan.trunk_port ? "selected" : ""}>${t}</option>`).join("");
  $("#dp-access").value = d.plan.access_digit ?? "9";
  $("#dp-unknown").checked = d.plan.unknown_to_trunk !== false;
  $("#dp-exclusions").value = (d.plan.exclusions || []).join(", ");
}
function dialPlanFromForm() {
  const saved = { plan: {
    trunk_port: $("#dp-trunk").value,
    access_digit: $("#dp-access").value.trim(),
    unknown_to_trunk: $("#dp-unknown").checked,
    exclusions: $("#dp-exclusions").value.split(",").map((s) => s.trim()).filter(Boolean),
  }};
  return saved;
}
$("#dp-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/dialplan", { body: { ...dialPlanFromForm(), preview: true } });
    $("#dp-out").hidden = false;
    $("#dp-out").textContent =
      (r.warnings.length ? "! " + r.warnings.join("\n! ") + "\n\n" : "") +
      r.commands.join("\n");
  })
);
$("#dp-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/dialplan", { body: dialPlanFromForm() });
    $("#dp-out").hidden = false;
    $("#dp-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length
        ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
        : "✓ dial plan applied" +
          (r.warnings.length ? "\n! " + r.warnings.join("\n! ") : ""));
    toast(r.errors.length ? "applied with errors" : "dial plan applied", !!r.errors.length);
    await loadPeers();
  })
);

// ---------- SIP trunk ----------
async function loadSipTrunk() {
  const d = await api("/api/siptrunk");
  const t = d.trunk || {};
  $("#st-en").checked = !!t.enabled;
  $("#st-target").value = t.target || "";
  $("#st-user").value = t.username || "";
  $("#st-pass").value = "";
  $("#st-pass").placeholder = t.password_set ? "(kept if blank)" : "";
  $("#st-realm").value = t.realm || "";
  $("#st-reg").checked = t.register !== false;
  $("#st-cid").value = t.caller_id || "";
  $("#st-subnets").value = (t.subnets || []).join(", ");
  $("#st-egress").innerHTML = `<option value="">default routing</option>` +
    d.interfaces.map((i) =>
      `<option ${i === t.egress ? "selected" : ""}>${i}</option>`).join("");
}
function sipTrunkFromForm() {
  return { trunk: {
    enabled: $("#st-en").checked,
    target: $("#st-target").value.trim(),
    username: $("#st-user").value.trim(),
    password: $("#st-pass").value,
    realm: $("#st-realm").value.trim(),
    register: $("#st-reg").checked,
    caller_id: $("#st-cid").value.trim(),
    egress: $("#st-egress").value,
    subnets: $("#st-subnets").value.split(",").map((s) => s.trim()).filter(Boolean),
  }};
}
$("#st-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/siptrunk", { body: { ...sipTrunkFromForm(), preview: true } });
    $("#st-out").hidden = false;
    $("#st-out").textContent =
      (r.warnings.length ? "! " + r.warnings.join("\n! ") + "\n\n" : "") +
      r.commands.join("\n");
  })
);
$("#st-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/siptrunk", { body: sipTrunkFromForm() });
    $("#st-out").hidden = false;
    $("#st-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length
        ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
        : "✓ SIP trunk applied" +
          (r.warnings.length ? "\n! " + r.warnings.join("\n! ") : ""));
    toast(r.errors.length ? "applied with errors" : "SIP trunk applied", !!r.errors.length);
    await loadPeers();
  })
);

function renderPeerTable() {
  const f = $("#peer-filter").value.toLowerCase();
  const rows = PEERS.filter((p) =>
    !f || JSON.stringify(p).toLowerCase().includes(f)).map(peerRow).join("");
  $("#peer-table tbody").innerHTML = rows || `<tr><td colspan="7">no dial peers</td></tr>`;
  $$("#peer-table [data-edit]").forEach((b) =>
    b.addEventListener("click", () => openPeerEditor(
      PEERS.find((p) => p.tag == b.dataset.edit))));
  $$("#peer-table [data-copy]").forEach((b) =>
    b.addEventListener("click", () => openPeerEditor(
      PEERS.find((p) => p.tag == b.dataset.copy), true)));
  $$("#peer-table [data-del]").forEach((b) =>
    b.addEventListener("click", () => deletePeer(Number(b.dataset.del))));
}
$("#peer-filter").addEventListener("input", renderPeerTable);

function openPeerEditor(p, asCopy) {
  EDITING_PEER = asCopy ? null : p;   // a copy is a brand-new peer
  $("#peer-editor").hidden = false;
  $("#peer-editor-title").textContent = asCopy
    ? `New dial peer (copy of ${p.tag} — set a new tag & pattern)`
    : p ? `Edit dial peer ${p.tag}` : "New dial peer";
  $("#pe-tag").value = p && !asCopy ? p.tag : nextPeerTag();
  $("#pe-tag").disabled = !!p && !asCopy;
  $("#pe-kind").value = p?.kind || "pots";
  $("#pe-desc").value = p?.description || "";
  $("#pe-pattern").value = p?.destination_pattern || "";
  $("#pe-incoming").value = p?.incoming_called_number || "";
  $("#pe-port").innerHTML = `<option value=""></option>` +
    VOICE_PORT_NAMES.map((v) => `<option ${v === p?.port ? "selected" : ""}>${v}</option>`).join("");
  $("#pe-fwd").value = p?.forward_digits || "";
  $("#pe-prefix").value = p?.prefix || "";
  $("#pe-did").checked = !!p?.direct_inward_dial;
  $("#pe-sipreg").checked = !!p?.auth_username;
  $("#pe-authuser").value = p?.auth_username || "";
  $("#pe-authpw").value = "";
  updateSipRegVisibility();
  $("#pe-extra").value = "";
  const cur = $("#pe-current");
  if (p && p.raw_lines && p.raw_lines.length) {
    cur.hidden = false;
    cur.textContent = (asCopy ? "copied from peer " + p.tag + ":"
                              : "current config on router:") +
      "\n dial-peer voice " + p.tag + " " + p.kind +
      "\n  " + p.raw_lines.join("\n  ");
  } else {
    cur.hidden = true;
  }
  $("#pe-target").value = p?.session_target || "";
  $("#pe-proto").value = p?.session_protocol || "";
  $("#pe-codec").value = p?.codec || "";
  $("#pe-dtmf").value = p?.dtmf_relay || "";
  $("#pe-vad").value = p?.vad === false ? "off" : p?.vad === true ? "on" : "";
  $("#pe-pref").value = p?.preference || "";
  $("#pe-xout").value = p?.translation_profile_out || "";
  $("#pe-huntstop").checked = !!p?.huntstop;
  updatePeerKindVisibility();
  updatePeerPortBox();
  // outside-ring checkbox: only for extension-like peers (numeric pattern)
  const rnum = (p?.destination_pattern || "").trim();
  const ringRow = $("#pe-ring-row");
  ringRow.hidden = !/^\d{2,6}$/.test(rnum);
  if (!ringRow.hidden) {
    $("#pe-ring").dataset.num = rnum;
    $("#pe-ring").checked = false;
    ringMembers().then((m) => { $("#pe-ring").checked = m.includes(rnum); });
  }
  $("#pe-preview-out").hidden = true;
  $("#peer-editor").scrollIntoView({ behavior: "smooth" });
}

// ---- inbound outside-call ring group (SIP trunk -> extensions) ----
let RING = null;
async function ringMembers(force) {
  if (RING === null || force) {
    try { RING = (await api("/api/ringgroup")).members; }
    catch { RING = []; }
  }
  return RING;
}
async function toggleRing(box, number) {
  const num = (number || "").replace(/\D/g, "");
  if (!num) { box.checked = false; return toast("save the number first", true); }
  try {
    const r = await api("/api/ringgroup", { body: { number: num, member: box.checked } });
    RING = r.members;
    if (r.errors?.length) return toast("ring group update had errors", true);
    toast(box.checked
      ? `${num} rings on outside calls (${r.members.length} in group)`
      : `${num} removed (${r.members.length} in group)`);
    if (r.warnings?.length) toast(r.warnings[0], true);
  } catch (e) { box.checked = !box.checked; toast(e.message, true); }
}
$("#pe-ring").addEventListener("change", () =>
  toggleRing($("#pe-ring"), $("#pe-ring").dataset.num));
$("#ph-ring").addEventListener("change", () =>
  toggleRing($("#ph-ring"), $("#ph-num").value));

// ---- voice-port settings inline in the peer editor (one-stop shop) ----
let VP_INFO = null;
async function updatePeerPortBox() {
  const port = $("#pe-port").value;
  const box = $("#pe-portbox");
  const analog = port && $("#pe-kind").value === "pots" && !port.includes(":");
  box.hidden = !analog;          // T1 trunk ports have no per-line settings
  if (!analog) return;
  if (!VP_INFO) {
    try { VP_INFO = (await api("/api/voiceports")).voice_ports; }
    catch { return; }
  }
  const v = VP_INFO.find((x) => x.name === port);
  if (!v) { box.hidden = true; return; }
  $("#pe-portname").textContent = v.name;
  $("#pe-vpsig").textContent = v.signal ? ` — signaling: ${v.signal}` : "";
  $("#pe-vpdesc").value = v.description || "";
  $("#pe-vpplar").value = v.plar || "";
  $("#pe-vpopx").checked = !!v.plar_opx;
}
$("#pe-port").addEventListener("change", updatePeerPortBox);
$("#pe-vpapply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const port = $("#pe-port").value;
    const plar = $("#pe-vpplar").value.trim();
    const body = { port, description: $("#pe-vpdesc").value.trim() };
    if (plar) { body.number = plar; body.opx = $("#pe-vpopx").checked; }
    else body.clear = true;
    const r = await api("/api/voiceports/plar", { body });
    toast(r.errors?.length ? "port update had errors" : `voice port ${port} updated`,
          !!r.errors?.length);
    VP_INFO = null;              // refetch next time
    await updatePeerPortBox();
  })
);
function nextPeerTag() {
  const used = new Set(PEERS.map((p) => p.tag));
  let t = 2000;
  while (used.has(t)) t++;
  return t;
}
function updatePeerKindVisibility() {
  const kind = $("#pe-kind").value;
  $$(".pots-only").forEach((el) => (el.style.display = kind === "pots" ? "" : "none"));
  $$(".voip-only").forEach((el) => (el.style.display = kind === "voip" ? "" : "none"));
}
$("#pe-kind").addEventListener("change", updatePeerKindVisibility);
function updateSipRegVisibility() {
  const on = $("#pe-sipreg").checked && $("#pe-kind").value === "pots";
  $$(".sipreg-only").forEach((el) => (el.style.display = on ? "" : "none"));
}
$("#pe-sipreg").addEventListener("change", () => {
  updateSipRegVisibility();
  if ($("#pe-sipreg").checked && !$("#pe-authuser").value.trim())
    $("#pe-authuser").value = $("#pe-pattern").value.trim();
});
$("#peer-new").addEventListener("click", () => openPeerEditor(null));
$("#pe-cancel").addEventListener("click", () => ($("#peer-editor").hidden = true));

function peerFromForm() {
  const kind = $("#pe-kind").value;
  const peer = {
    tag: Number($("#pe-tag").value),
    kind,
    description: $("#pe-desc").value.trim(),
    destination_pattern: $("#pe-pattern").value.trim(),
    incoming_called_number: $("#pe-incoming").value.trim(),
  };
  if (kind === "pots") {
    peer.port = $("#pe-port").value;
    peer.forward_digits = $("#pe-fwd").value.trim();
    peer.prefix = $("#pe-prefix").value.trim();
    peer.direct_inward_dial = $("#pe-did").checked;
    if ($("#pe-sipreg").checked) {
      if ($("#pe-authpw").value) {
        peer.auth_username = $("#pe-authuser").value.trim() || peer.destination_pattern;
        peer.auth_password = $("#pe-authpw").value;
      } else if (!EDITING_PEER?.auth_username) {
        toast("SIP registration needs a password (existing credentials are kept if editing)", true);
      } // editing with blank password = keep the credentials already on the router
    } else if (EDITING_PEER?.auth_username) {
      peer._clear = { ...(peer._clear || {}), auth_username: true };
      peer.prev_auth_username = EDITING_PEER.auth_username;
    }
  } else {
    peer.session_target = $("#pe-target").value.trim();
    peer.session_protocol = $("#pe-proto").value;
    peer.codec = $("#pe-codec").value;
    peer.dtmf_relay = $("#pe-dtmf").value;
    if ($("#pe-vad").value) peer.vad = $("#pe-vad").value === "on";
  }
  if ($("#pe-pref").value) peer.preference = Number($("#pe-pref").value);
  peer.translation_profile_out = $("#pe-xout").value.trim();
  peer.huntstop = $("#pe-huntstop").checked;
  const extra = $("#pe-extra").value.split("\n").map((l) => l.trim()).filter(Boolean);
  if (extra.length) peer.extra_lines = extra;
  // when editing, emit `no ...` for fields that were set and are now blank
  if (EDITING_PEER) {
    const clear = {};
    const map = { description: "description", destination_pattern: "destination_pattern",
      incoming_called_number: "incoming_called_number", port: "port",
      forward_digits: "forward_digits", prefix: "prefix",
      direct_inward_dial: "direct_inward_dial", session_target: "session_target",
      codec: "codec", dtmf_relay: "dtmf_relay" };
    for (const k of Object.keys(map))
      if (EDITING_PEER[k] && !peer[k]) clear[k] = true;
    peer._clear = clear;
  }
  return peer;
}

$("#pe-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/dialpeers/preview", { body: { peer: peerFromForm() } });
    $("#pe-preview-out").hidden = false;
    $("#pe-preview-out").textContent = r.commands.join("\n");
  })
);
$("#pe-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/dialpeers/apply", { body: { peer: peerFromForm() } });
    if (r.errors.length) {
      $("#pe-preview-out").hidden = false;
      $("#pe-preview-out").textContent = "ERRORS:\n" +
        r.errors.map((x) => x.command + "\n  " + x.output).join("\n");
      toast("applied with errors", true);
    } else {
      toast("dial peer applied");
      $("#peer-editor").hidden = true;
    }
    await loadPeers();
  })
);
async function deletePeer(tag) {
  if (!confirm(`Delete dial peer ${tag}?`)) return;
  try {
    await api("/api/dialpeers/apply", { body: { peer: { tag }, delete: true } });
    toast(`dial peer ${tag} removed`);
    await loadPeers();
  } catch (e) { toast(e.message, true); }
}

// ---------- voice ports (+ bulk numbering) ----------
async function loadPorts() {
  const d = await api("/api/voiceports");
  $("#vp-table tbody").innerHTML = d.voice_ports.map((v) => `<tr data-vport="${v.name}">
    <td><input type="checkbox" class="vp-sel" value="${v.name}"></td>
    <td>${v.name}</td><td>${v.signal || ""}</td><td>${v.description || ""}</td>
    <td>${v.dial_peers.map((p) => `<span class="flag">${p.tag}→${p.pattern || "?"}</span>`).join("")}</td>
    <td>
      <input class="vp-plar" value="${v.plar || ""}" placeholder="—" style="width:5em"
        title="number to auto-dial on off-hook">
      <label class="checkbox" style="display:inline"><input type="checkbox" class="vp-opx"
        ${v.plar_opx ? "checked" : ""} title="opx: delay ringdown until far end answers"> opx</label>
      <button class="small accent" data-plarset="${v.name}">set</button>
      ${v.plar ? `<button class="small danger" data-plarclear="${v.name}">clear</button>` : ""}
    </td>
  </tr>`).join("") || `<tr><td colspan="6">none</td></tr>`;
  $$(".vp-sel").forEach((c) => c.addEventListener("change", vpCount));
  $$("#vp-table [data-plarset]").forEach((b) =>
    b.addEventListener("click", () => setPlar(b.dataset.plarset, false, b)));
  $$("#vp-table [data-plarclear]").forEach((b) =>
    b.addEventListener("click", () => setPlar(b.dataset.plarclear, true, b)));
  vpCount();
}
async function loadDsp() {
  const out = $("#dsp-out");
  out.textContent = "loading…";
  const d = await api("/api/dsp");
  const dsps = d.modules.filter((m) => m.kind === "dsp");
  const cards = d.modules.filter((m) => m.kind === "voice");
  const modRow = (m) => `<tr><td>${m.pid}</td><td>${m.descr}</td>
    <td class="hint">${m.name.replace(/ on Slot/i, " — slot").replace(/ SubSlot /i, "/")}</td>
    <td class="hint">${m.sn}</td></tr>`;
  const grpRow = (g) => {
    const pct = g.credits_max ? Math.round(100 * g.credits_used / g.credits_max) : 0;
    const bad = g.up < g.dsps;
    return `<tr${bad ? ' style="color:var(--red)"' : ""}>
      <td>slot ${g.slot}</td><td>${g.up}/${g.dsps} DSPs up</td>
      <td>${g.credits_used}/${g.credits_max} credits (${pct}%)</td>
      <td>${g.voice_ch} voice + ${g.sig_ch} signaling ch</td></tr>`;
  };
  out.innerHTML = `
    <table><thead><tr><th>Module</th><th>Description</th><th>Location</th><th>Serial</th></tr></thead>
      <tbody>${dsps.map(modRow).join("") || `<tr><td colspan="4" style="color:var(--red)">
        NO PVDM MODULES — voice calls will have no media</td></tr>`}</tbody></table>
    <table style="margin-top:8px"><thead><tr><th>DSP farm</th><th>State</th><th>Usage</th><th>Channels in use</th></tr></thead>
      <tbody>${d.groups.map(grpRow).join("") || `<tr><td colspan="4">no DSP groups reported</td></tr>`}</tbody></table>
    ${cards.length ? `<p class="hint" style="margin-top:6px">Voice hardware: ${cards.map((c) => c.pid).join(", ")}</p>` : ""}`;
}
$("#dsp-refresh").addEventListener("click", (e) => busy(e.target, loadDsp));

async function setPlar(port, clear, btn) {
  const row = $(`#vp-table tr[data-vport="${port}"]`);
  const number = row.querySelector(".vp-plar").value.trim();
  if (!clear && !number) return toast("enter a number to ring down to", true);
  await busy(btn, async () => {
    const r = await api("/api/voiceports/plar", { body: {
      port, number, opx: row.querySelector(".vp-opx").checked, clear } });
    toast(r.errors.length
      ? port + ": " + r.errors.map((x) => x.output).join("; ")
      : clear ? "PLAR cleared on " + port
              : port + " now rings down to " + number, !!r.errors.length);
    await loadPorts();
  });
}
function vpSelected() {
  return $$(".vp-sel:checked").map((c) => c.value);
}
function vpCount() {
  $("#vp-selcount").textContent = vpSelected().length + " selected";
}
$("#vp-selall").addEventListener("change", (e) => {
  $$(".vp-sel").forEach((c) => (c.checked = e.target.checked));
  vpCount();
});
async function vpBulk(preview, btn) {
  const ports = vpSelected();
  if (!ports.length) return toast("select some ports first", true);
  const start = $("#vp-start").value.trim();
  if (!start) return toast("enter a start number", true);
  await busy(btn, async () => {
    const r = await api("/api/voiceports/bulk", { body: {
      ports, start_number: start,
      label_prefix: $("#vp-prefix").value.trim(), preview } });
    const out = $("#vp-bulk-out");
    out.hidden = false;
    out.textContent =
      (r.notes?.length ? "! " + r.notes.join("\n! ") + "\n\n" : "") +
      r.commands.join("\n") +
      (preview ? "" : "\n\n" + (r.errors.length
        ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
        : "✓ applied"));
    if (!preview) {
      toast(r.errors.length ? "applied with errors" : `numbers assigned to ${ports.length} ports`,
            !!r.errors?.length);
      await loadPorts();
    }
  });
}
$("#vp-bulk-preview").addEventListener("click", (e) => vpBulk(true, e.target));
$("#vp-bulk-apply").addEventListener("click", (e) => vpBulk(false, e.target));

// ---------- phones ----------
// the real list comes from the server (phones.PHONE_MODELS) on load; this
// keeps the editor usable if that call hasn't landed yet
let phoneModels = { auto: "auto" };
function fillModelSelect(models) {
  phoneModels = models || phoneModels;
  const sel = $("#ph-model");
  if (sel.options.length === Object.keys(phoneModels).length) return;
  sel.innerHTML = Object.entries(phoneModels).map(
    ([k, v]) => `<option value="${k}">${v}</option>`).join("");
}
// what to preselect in the editor for a phone the switch just told us about.
// CDP can't tell us which firmware a 79xx runs, so assume SCCP — that's the
// path CME 7.1 supports natively and what ex-CUCM phones arrive running.
function modelFromPlatform(platform) {
  const p = (platform || "").toLowerCase();
  if (/\b(88\d\d|78\d\d)\b/.test(p)) return "cisco88xx";
  if (/\b79\d\d\b/.test(p)) return "cisco79xx-sccp";
  if (p.includes("spa")) return "spa5xx";
  if (p.includes("soundpoint") || p.includes("spip")) return "polycom-soundpoint";
  if (p.includes("polycom") || p.includes("vvx")) return "polycom";
  return "auto";
}
function typeFromPlatform(platform) {
  const m = /\b(79\d\d)\b/.exec(platform || "");
  return m ? m[1] : "";
}
// the SCCP type only means anything to CME, which only sees SCCP phones
function syncTypeField() {
  $("#ph-type-wrap").hidden = $("#ph-proto").value !== "sccp";
}
$("#ph-proto").addEventListener("change", syncTypeField);
fillModelSelect();
async function loadPhones() {
  loadDirectory().catch(() => {});
  loadXmlApps().catch(() => {});
  const d = await api("/api/phones");
  fillModelSelect(d.phone_models);
  $("#ph-type-list").innerHTML = (d.sccp_types || []).map(
    (t) => `<option value="${t}">`).join("");
  $("#cme-opt150").checked = !!d.option_150;
  const g = d.global;
  $("#cme-status").innerHTML = g && g.mode === "cme"
    ? `Registrar <b>enabled</b> — mode ${g.mode}, source ${g.source_address || "?"}:${g.port || 5060},
       max ${g.max_pool ?? "?"} phones / ${g.max_dn ?? "?"} numbers.
       Provisioning files served from flash: ${d.tftp_files.length} file(s).`
    : `Registrar <b>not enabled</b> (mode: ${g ? g.mode || "unset" : "none"}) —
       hit "Enable / update registrar" once. Server IP will be ${d.server_ip}.`;
  $("#phone-table tbody").innerHTML = d.phones.map((p) => `<tr data-phnum="${p.number || ""}">
    <td>${p.protocol} ${p.pool_id}</td>
    <td>${p.phone_type || (p.model && p.model !== "auto"
                            ? (phoneModels[p.model] || p.model)
                            : p.vendor)}</td><td>${p.mac || ""}</td>
    <td>${p.number || "?"}</td><td>${p.label || ""}</td>
    <td><button class="small" data-phedit='${JSON.stringify(p).replace(/'/g, "&#39;")}'>edit</button>
        <button class="small" data-phreboot="${p.mac || ""}" title="bounce PoE on its switch port">reboot</button>
        <button class="small danger" data-phdel='${JSON.stringify(p).replace(/'/g, "&#39;")}'>del</button></td>
  </tr>`).join("") || `<tr><td colspan="6">no phones provisioned</td></tr>`;
  $$("#phone-table [data-phreboot]").forEach((b) =>
    b.addEventListener("click", () =>
      busy(b, async () => {
        const r = await api("/api/phones/reboot", { body: { mac: b.dataset.phreboot } });
        toast("power-cycled phone on " + r.port);
      })));
  $$("#phone-table [data-phedit]").forEach((b) =>
    b.addEventListener("click", () => {
      const p = JSON.parse(b.dataset.phedit);
      openPhoneEditor(p.mac, p.number, p.label, p.protocol, p.model,
                      p.phone_type);
    }));
  $$("#phone-table [data-phdel]").forEach((b) =>
    b.addEventListener("click", async () => {
      const p = JSON.parse(b.dataset.phdel);
      if (!confirm(`Remove ${p.protocol} phone ${p.number || p.mac}?`)) return;
      try {
        await api("/api/phones/apply", { body: { delete: true,
          phone: { protocol: p.protocol, pool_id: p.pool_id,
                   ephone_id: p.pool_id, mac: p.mac } } });
        toast("phone removed");
        await loadPhones();
      } catch (e) { toast(e.message, true); }
    }));
}
$("#rsa-create").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const body = {
      number: $("#rsa-num").value.trim(),
      label: $("#rsa-label").value.trim(),
      username: $("#rsa-user").value.trim(),
      password: $("#rsa-pass").value.trim(),
      subnet: $("#rsa-subnet").value.trim(),
    };
    if (!body.number) return toast("enter an extension number", true);
    const r = await api("/api/phones/sipaccount", { body });
    const out = $("#rsa-out");
    out.hidden = false;
    if (r.errors?.length) {
      out.textContent = "ERRORS:\n" +
        r.errors.map((x) => x.command + " → " + x.output).join("\n");
      return toast("account creation had errors", true);
    }
    const c = r.credentials;
    out.textContent =
      `✓ account created — give the user these settings:\n\n` +
      `  SIP server / registrar : ${c.server}:${c.port}\n` +
      `  Username / auth ID     : ${c.username}\n` +
      `  Password               : ${c.password}\n` +
      `  Number / extension     : ${c.number}\n\n` +
      `Codec G.711u, DTMF RFC2833. The device must reach ${c.server} ` +
      `(routed subnets are fine).`;
    toast(`SIP account ${c.number} created`);
    await loadPhones();
  })
);

function openPhoneEditor(mac, num, label, proto, model, phoneType) {
  $("#phone-editor").hidden = false;
  $("#ph-mac").value = mac || "";
  $("#ph-num").value = num || "";
  $("#ph-label").value = label || "";
  $("#ph-ring").checked = false;
  if (num) ringMembers().then((m) => { $("#ph-ring").checked = m.includes(String(num)); });
  $("#ph-proto").value = proto ||
    (mac && mac.replace(/[^0-9a-fA-F]/g, "").toLowerCase().startsWith("0004f2")
      ? "sip" : "sccp");
  $("#ph-model").value = model || "auto";
  $("#ph-type").value = phoneType || "";
  syncTypeField();
  $("#ph-mac").focus();
}
$("#phone-new").addEventListener("click", () => openPhoneEditor());
$("#ph-cancel").addEventListener("click", () => ($("#phone-editor").hidden = true));
$("#ph-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/phones/apply", { body: { phone: {
      protocol: $("#ph-proto").value,
      model: $("#ph-model").value,
      phone_type: $("#ph-type").value.trim(),
      mac: $("#ph-mac").value.trim(),
      number: $("#ph-num").value.trim(),
      label: $("#ph-label").value.trim() } } });
    $("#phone-out").hidden = false;
    $("#phone-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
                       : "✓ applied — now Push provisioning files & power-cycle the phone");
    toast(r.errors.length ? "applied with errors" : "phone saved", !!r.errors.length);
    $("#phone-editor").hidden = true;
    await loadPhones();
  })
);
$("#cme-setup").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/phones/setup",
                        { body: { option_150: $("#cme-opt150").checked } });
    $("#phone-out").hidden = false;
    $("#phone-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
                       : "✓ registrar configured");
    toast(r.errors.length ? "errors — see output" : "SIP registrar enabled", !!r.errors.length);
    await loadPhones();
  })
);
$("#phone-push").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/phones/pushfiles", { body: {} });
    $("#phone-out").hidden = false;
    $("#phone-out").textContent =
      "pushed to flash: " + (r.pushed.join(", ") || "(none)") +
      (r.tftp_commands.length ? "\n" + r.tftp_commands.join("\n") : "") +
      (r.errors.length ? "\n\nERRORS:\n" + r.errors.map((x) => x.file + ":\n" + x.output).join("\n\n") : "");
    toast(r.errors.length ? "some files failed" : "provisioning files live on router TFTP",
          !!r.errors.length);
    await loadPhones();
  })
);
// ---------- XML phone services ----------
const XML_BUTTONS = { services: "Services", directories: "Directories",
                      messages: "Messages", information: "Information",
                      idle: "Idle screen" };
async function loadXmlApps() {
  loadScreenArt().catch(() => {});
  const d = await api("/api/phones/xmlurls");
  $("#xml-idle-secs").value = d.idle_seconds || "";
  $("#xml-idle-text").value = d.idle_text || "";
  $("#xml-top-text").value = d.top_text || "";
  const rows = Object.entries(d.urls).map(([k, url]) => {
    // the menu URL is what the Services key opens; name the app it lands on
    const app = k === "services" ? "menu of all apps"
              : k === "directories" ? "show directory"
              : k === "messages" ? "recent calls"
              : k === "information" ? "extension states" : "idle text";
    return `<tr><td>${XML_BUTTONS[k] || k}</td><td>${app}</td>
      <td><a href="${url}" target="_blank" class="mono">${url}</a></td></tr>`;
  }).join("");
  $("#xml-table tbody").innerHTML = rows ||
    `<tr><td colspan="3">no app URL yet — is this app reachable by name/IP?</td></tr>`;
  $("#xml-apply").disabled = !d.sccp;
  $("#xml-apply").title = d.sccp ? "" :
    "telephony-service is not enabled — SCCP phones aren't in use";
}
function xmlUrlsPost(body, done) {
  return async (e) => busy(e.target, async () => {
    const r = await api("/api/phones/xmlurls", { body });
    $("#xml-out").hidden = false;
    $("#xml-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
                       : "✓ applied — power-cycle the SCCP phones to pick it up");
    toast(r.errors.length ? "errors — see output" : done, !!r.errors.length);
    await loadXmlApps();
  });
}
$("#xml-apply").addEventListener("click", xmlUrlsPost({}, "service URLs applied"));
$("#xml-remove").addEventListener("click",
  xmlUrlsPost({ remove: true }, "service URLs removed"));
async function loadScreenArt() {
  const d = await api("/api/phones/screenart");
  $("#scr-ss-min").value = d.vvx_screensaver_min || 0;
}
async function uploadArt(kind, input, btn) {
  const f = input.files[0];
  if (!f) return toast("choose an image first", true);
  await busy(btn, async () => {
    const fd = new FormData();
    fd.append("kind", kind);
    fd.append("image", f);
    const r = await fetch("/api/phones/screenart", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok || d.error) return toast(d.error || "upload failed", true);
    toast((d.warning ? d.warning + " — " : "") + (d.next || "uploaded"));
    input.value = "";
  });
}
$("#scr-bg-up").addEventListener("click", (e) => uploadArt("bg", $("#scr-bg-file"), e.target));
$("#scr-ss-up").addEventListener("click", (e) => uploadArt("ssaver", $("#scr-ss-file"), e.target));
$("#scr-ss-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    await api("/api/settings", { body: { phones: {
      vvx_screensaver_min: parseInt($("#scr-ss-min").value || "0", 10) || 0 } } });
    toast("screensaver timing saved — Push provisioning files + reboot the VVX");
  })
);
$("#xml-idle-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    await api("/api/settings", { body: { phones: {
      idle_seconds: parseInt($("#xml-idle-secs").value || "0", 10) || 0,
      idle_text: $("#xml-idle-text").value.trim(),
      top_text: $("#xml-top-text").value.trim() } } });
    toast("idle screen saved — Push provisioning files, or re-apply to SCCP phones");
    await loadXmlApps();
  })
);

async function loadDirectory() {
  const d = await api("/api/phones/directory");
  $("#dir-count").textContent = d.entries.length + " entries";
  $("#dir-text").value = d.entries.map((e) =>
    [e.number, e.first, e.last].join(" | ")).join("\n");
}
$("#dir-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const entries = $("#dir-text").value.split("\n").map((l) => {
      const [number, first, last] = l.split("|").map((s) => (s || "").trim());
      return { number, first, last };
    }).filter((e) => e.number);
    const r = await api("/api/phones/directory", { body: { entries } });
    toast(`directory saved: ${r.count} entries` +
          (r.skipped ? ` (${r.skipped} skipped — bad numbers)` : ""));
    await loadDirectory();
  })
);

$("#phone-scan").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/phones/discover");
    $("#detect-table tbody").innerHTML = r.phones.map((p) => `<tr>
      <td>${p.switch_port}</td><td>${p.poe_device || p.platform}</td>
      <td>${p.mac || "?"}</td>
      <td>${p.poe_power != null ? p.poe_power.toFixed(1) + "W" : ""}</td>
      <td>${p.provisioned ? "provisioned ✓" : "new"}</td>
      <td>${p.mac ? `<button class="small accent" data-prov="${p.mac}"
        data-model="${modelFromPlatform(p.platform || p.poe_device)}"
        data-type="${typeFromPlatform(p.platform || p.poe_device)}">provision</button>` : ""}</td>
    </tr>`).join("") || `<tr><td colspan="6">no phones detected via CDP</td></tr>`;
    $$("#detect-table [data-prov]").forEach((b) =>
      b.addEventListener("click", () => {
        // a recognised model implies its protocol (79xx -> SCCP, the rest
        // SIP); when the platform string told us nothing, fall back to the
        // MAC heuristic in openPhoneEditor
        const model = b.dataset.model;
        const proto = model === "auto" ? ""
                    : model.endsWith("-sccp") ? "sccp" : "sip";
        openPhoneEditor(b.dataset.prov, "", "", proto, model, b.dataset.type);
      }));
  })
);

// ---------- extension grid (dashboard) ----------
let extTimer = null;
let extBusy = false;
let swDashBusy = false;
async function loadSwitchDash() {
  if (swDashBusy) return;
  swDashBusy = true;
  try {
    const d = await api("/api/switch/overview");
    const up = d.ports.filter((p) => p.status === "connected");
    const poeOn = d.ports.filter((p) => p.poe_oper === "on");
    const watts = poeOn.reduce((s, p) => s + (p.poe_power || 0), 0);
    const errs = d.ports.filter((p) => p.status === "err-disabled");
    const card = (k, v) =>
      `<div class="card"><div class="k">${k}</div><div class="v">${v}</div></div>`;
    $("#sw-dash-cards").innerHTML =
      card("Ports up", `${up.length} / ${d.ports.length}`) +
      card("PoE devices", poeOn.length) +
      card("PoE draw", watts.toFixed(1) + " W") +
      card("VLANs", d.vlans.length) +
      (errs.length ? card("err-disabled!", errs.map((p) => p.port).join(" ")) : "");
    setShut(d.port_shut);
    renderSwPortGrid(d.ports);
  } finally {
    swDashBusy = false;
  }
}
$("#sw-dash-refresh").addEventListener("click", (e) => busy(e.target, loadSwitchDash));

// clickable switch port tiles
let SW_DASH_PORTS = [];
function renderSwPortGrid(ports) {
  SW_DASH_PORTS = ports;
  $("#sw-port-grid").innerHTML = ports.map((p, i) => {
    const cls = p.status === "connected" ? "up"
      : p.status === "disabled" ? "shut"
      : p.status === "err-disabled" ? "errd" : "down";
    const dev = p.neighbor || (p.poe_device && p.poe_device !== "n/a" ? p.poe_device : "") || p.name || "";
    return `<div class="port ${cls}" data-pi="${i}"
      title="${p.port} — ${p.status}, vlan ${p.vlan}${p.poe_power ? ", " + p.poe_power.toFixed(1) + "W" : ""}${dev ? " — " + dev : ""}">
      <div class="pn">${p.port.replace(/^(Gi|Te|Fa)\d+\/\d+\//, "$1 ")}</div>
      <div class="pv">vlan ${p.vlan}${p.poe_oper === "on" ? " ⚡" : ""}</div>
      <div class="pd">${dev || (p.status === "connected" ? "link up" : p.status === "disabled" ? "SHUTDOWN" : "—")}</div>
    </div>`;
  }).join("");
  $$("#sw-port-grid .port").forEach((el) =>
    el.addEventListener("click", () => {
      const p = SW_DASH_PORTS[Number(el.dataset.pi)];
      $("#sw-port-edit").hidden = false;
      $("#spe-name").textContent = p.port;
      $("#spe-enabled").checked = p.status !== "disabled";
      $("#spe-mode").value = "";
      $("#spe-vlan").value = /^\d+$/.test(p.vlan) ? p.vlan : "";
      $("#spe-native").value = "";
      $("#spe-allowed").value = "";
      updateSpeModeVisibility(p.vlan === "trunk" ? "trunk" : "access");
      $("#spe-poe").value = p.poe_admin || "";
      $("#spe-desc").value = p.name || "";
      $("#sw-port-edit").scrollIntoView({ behavior: "smooth", block: "nearest" });
    }));
}
function updateSpeModeVisibility(effective) {
  const m = $("#spe-mode").value || effective ||
    ($("#spe-mode").dataset.effective || "access");
  $("#spe-mode").dataset.effective = effective || $("#spe-mode").dataset.effective || "access";
  $$(".spe-access").forEach((el) => (el.style.display = m === "trunk" ? "none" : ""));
  $$(".spe-trunk").forEach((el) => (el.style.display = m === "trunk" ? "" : "none"));
}
$("#spe-mode").addEventListener("change", () => updateSpeModeVisibility());
$("#spe-cancel").addEventListener("click", () => ($("#sw-port-edit").hidden = true));
$("#spe-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const port = $("#spe-name").textContent;
    const p = SW_DASH_PORTS.find((x) => x.port === port);
    const set = {};
    const en = $("#spe-enabled").checked;
    if (en !== (p.status !== "disabled")) set.enabled = en;
    const mode = $("#spe-mode").value;
    if (mode === "trunk") {
      set.mode = "trunk";
      if ($("#spe-native").value.trim()) set.native_vlan = Number($("#spe-native").value);
      if ($("#spe-allowed").value.trim()) set.allowed_vlans = $("#spe-allowed").value.trim();
      if (p.vlan !== "trunk" &&
          !confirm(`Convert ${p.port} to a TRUNK? Whatever's plugged in must tag its traffic (or use the native vlan).`)) return;
    } else if (mode === "access") {
      set.mode = "access";
      if ($("#spe-vlan").value.trim()) set.vlan = Number($("#spe-vlan").value);
      if (p.vlan === "trunk" &&
          !confirm(`Convert ${p.port} from TRUNK to access? If this is your uplink, everything behind it drops.`)) return;
    } else {
      const vlan = $("#spe-vlan").value.trim();
      if (vlan && vlan !== String(p.vlan)) set.vlan = Number(vlan);
    }
    if ($("#spe-poe").value && $("#spe-poe").value !== p.poe_admin) set.poe = $("#spe-poe").value;
    const desc = $("#spe-desc").value.trim();
    if (desc !== (p.name || "")) set.description = desc;
    if (!Object.keys(set).length) return toast("no changes on " + port);
    const r = await api("/api/switch/port", { body: { port, set, keep_old: $("#sw-port-edit .shut-keep").checked } });
    toast(r.errors?.length ? port + ": errors — see console" : port + " updated" + shutNote(r),
          !!r.errors?.length);
    if (r.trunks_updated?.length)
      toast(`vlan ${set.vlan} also allowed on trunk ${r.trunks_updated.join(", ")}`);
    $("#sw-port-edit").hidden = true;
    await loadSwitchDash();
  })
);

// router interface tiles
let RTR_IFS = [];
async function loadRouterIfs() {
  const d = await api("/api/interfaces");
  RTR_IFS = d.interfaces;
  setShut(d.port_shut);
  $("#rtr-if-panel").hidden = false;
  const ifTiles = d.interfaces.map((i, idx) => {
    const up = i.oper === "up" && !i.shutdown;
    const cls = i.shutdown ? "shut" : up ? "up" : "down";
    const ip = i.ip && i.ip.address === "dhcp"
      ? (i.live_ip ? i.live_ip + " (dhcp)" : "dhcp — no lease")
      : i.ip ? i.ip.address
      : i.unnumbered ? "unnum " + i.unnumbered.replace("GigabitEthernet", "Gi").replace("Loopback", "Lo") : "";
    return `<div class="port ${cls}" data-ri="${idx}"
      title="${i.name} — ${i.shutdown ? "admin shutdown" : i.oper}${i.description ? " — " + i.description : ""}">
      <div class="pn">${i.name.replace("GigabitEthernet", "Gi").replace("Serial", "Se").replace("Loopback", "Lo")}</div>
      <div class="pv">${ip || "no ip"}</div>
      <div class="pd">${i.description || (i.shutdown ? "SHUTDOWN" : i.oper)}</div>
    </div>`;
  });
  const t1Tiles = d.controllers.map((c) => `
    <div class="port ${c.up ? "up" : "down"}" data-t1="${c.id}"
      title="controller ${c.type} ${c.id} — ${c.up ? "up" : "down"} — click to open T1 tab">
      <div class="pn">${c.type} ${c.id}</div>
      <div class="pv">${c.pri ? "PRI" : ""}${c.pri && c.data_groups ? " + " : ""}${c.data_groups ? c.data_groups + " data" : ""}</div>
      <div class="pd">${c.up ? "carrier up" : "no carrier"}</div>
    </div>`);
  $("#rtr-if-grid").innerHTML = ifTiles.join("") + t1Tiles.join("");
  $$("#rtr-if-grid .port[data-ri]").forEach((el) =>
    el.addEventListener("click", () => {
      const i = RTR_IFS[Number(el.dataset.ri)];
      $("#rtr-if-edit").hidden = false;
      $("#rie-name").textContent = i.name;
      $("#rie-enabled").checked = !i.shutdown;
      $("#rie-desc").value = i.description || "";
      $("#rtr-if-edit").scrollIntoView({ behavior: "smooth", block: "nearest" });
    }));
  $$("#rtr-if-grid .port[data-t1]").forEach((el) =>
    el.addEventListener("click", () =>
      $$("#tabs button").find((b) => b.dataset.tab === "t1")?.click()));
}
$("#rtr-if-refresh").addEventListener("click", (e) => busy(e.target, loadRouterIfs));
$("#rie-cancel").addEventListener("click", () => ($("#rtr-if-edit").hidden = true));
$("#rie-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const name = $("#rie-name").textContent;
    const i = RTR_IFS.find((x) => x.name === name);
    const en = $("#rie-enabled").checked;
    if (!en && !confirm(`Shut down ${name}? If the app manages the router through it, you'll cut yourself off.`)) return;
    const op = { action: "iface_update", name,
                 description: $("#rie-desc").value.trim(),
                 shutdown: !en, keep_old: $("#rtr-if-edit .shut-keep").checked };
    const r = await api("/api/ethernet/apply", { body: op });
    toast(r.errors?.length ? name + ": errors" : name + " updated" + shutNote(r), !!r.errors?.length);
    $("#rtr-if-edit").hidden = true;
    await loadRouterIfs();
  })
);

// extension tile click -> where it's actually configured. Analog lines
// open their dial peer in the editor on Call Routing (which also carries
// the voice-port settings inline); phones jump to their row on the
// Phones tab, with a highlight flash on arrival.
function gotoExtension(d) {
  if (d.kind === "analog") {
    $$("#tabs button").find((b) => b.dataset.tab === "routing")?.click();
    let tries = 0;
    const t = setInterval(() => {        // wait for the peer list to load
      const peer =
        PEERS.find((p) => p.port === d.where &&
                          p.destination_pattern === d.num) ||
        PEERS.find((p) => p.port === d.where);
      if (peer) { clearInterval(t); openPeerEditor(peer); }
      else if (++tries > 25) clearInterval(t);
    }, 150);
    return;
  }
  $$("#tabs button").find((b) => b.dataset.tab === "phones")?.click();
  const sel = `#phone-table tr[data-phnum="${d.num}"]`;
  let tries = 0;
  const t = setInterval(() => {          // wait for the tab's table to load
    const row = $(sel);
    if (row) {
      clearInterval(t);
      row.scrollIntoView({ behavior: "smooth", block: "center" });
      row.classList.add("row-flash");
      setTimeout(() => row.classList.remove("row-flash"), 2600);
    } else if (++tries > 25) clearInterval(t);
  }, 150);
}

// SIP trunk tile lives in the Interfaces & trunks grid; refreshed by the
// same fast poll as the extension grid (loadRouterIfs wipes it on re-render,
// the next poll puts it back)
function renderSipTrunkTile(t) {
  let el = $("#rtr-sip-tile");
  if (!t) { if (el) el.remove(); return; }
  if (!el) {
    const grid = $("#rtr-if-grid");
    if (!grid || !grid.children.length) return;  // panel not rendered yet
    el = document.createElement("div");
    el.id = "rtr-sip-tile";
    el.addEventListener("click", () => {
      $$("#tabs button").find((b) => b.dataset.tab === "routing")?.click();
      setTimeout(() => $("#sip-trunk-panel")?.scrollIntoView(
        { behavior: "smooth", block: "start" }), 100);
    });
    grid.appendChild(el);
  }
  const cls = t.state === "off" ? "down"
    : t.state === "failed" ? "shut" : "up";
  const pd = t.state === "connected"
    ? t.calls + (t.calls > 1 ? " calls up" : " call up")
    : t.state === "failed" ? t.note
    : t.state === "off" ? "not enabled" : (t.note || "ready");
  el.className = "port siptrunk " + cls;
  el.title = `SIP trunk → ${t.target} — click to configure`;
  el.innerHTML = `<div class="pn">SIP trunk</div>
    <div class="pv">${(t.target || "?").replace(/^(dns|ipv4):/, "")}</div>
    <div class="pd">${pd}</div>`;
}

// ---- what's plugged into the lines ----
const DEVICE_ICONS = {
  phone: '<path fill-rule="evenodd" d="M2 10C1 3.5 23 3.5 22 10v1.5h-5V9H7v2.5H2zM8 11h8l4 9H4zm4 2a2.5 2.5 0 1 0 0 5 2.5 2.5 0 0 0 0-5z"/>',
  modem: '<path fill-rule="evenodd" d="M1.5 13h21v8h-21zM4 16v2h2v-2zm4 0v2h2v-2zm4 0v2h2v-2zm6 0v2h2v-2z"/><path d="M3 7.5q3-7 6 0t6 0t6 0" fill="none" stroke="currentColor" stroke-width="2.2"/>',
};
const deviceIcon = (d) => DEVICE_ICONS[d]
  ? `<svg class="ext-ico" viewBox="0 0 24 24" role="img" aria-label="${d}">${DEVICE_ICONS[d]}</svg>` : "";
$("#ext-leg-phone").innerHTML = deviceIcon("phone") + "phone";
$("#ext-leg-modem").innerHTML = deviceIcon("modem") + "modem";
const markTime = (ts) => new Date(ts * 1000).toLocaleString([],
  { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
function lineWords(l) {
  if (!l) return "not checked yet";
  if (l.how === "registered") return "phone is registered";
  if (l.device) return `${l.device} ${l.how === "heard" ? "found" : "last used"} ${markTime(l.at)}`;
  return `nothing found ${markTime(l.tested)}`;
}
const plural = (n, one) => `${n} ${one}${n === 1 ? "" : "s"}`;
function checkWords(c) {
  if (!c) return "";
  if (c.running) return c.port ? `checking ${c.port} (${c.done + 1} of ${c.total})` : "starting the check…";
  if (c.cant) return `This router can't be tested: ${c.cant}. Its lines turn blue once they are used.`;
  const counts = [`${plural(c.heard, "phone")} found`, `${plural(c.empty, "line")} with nothing heard`];
  if (c.in_use) counts.push(`${c.in_use} in use`);
  if (c.unsure) counts.push(`${c.unsure} unsure`);
  if (c.skipped) counts.push(`${c.skipped} skipped (${c.reason})`);
  return (c.error ? `Check stopped: ${c.error}. So far: ` : `Checked ${markTime(c.finished)}: `) + counts.join(", ");
}
function renderCheck(d) {
  $("#ext-check").hidden = $("#ext-clear").hidden = !d.phone_lines;
  $("#ext-legend").hidden = !d.phone_lines;
  $("#ext-check").disabled = $("#ext-clear").disabled = !!d.check?.running;
  $("#ext-check-note").textContent = checkWords(d.check);
}
$("#ext-check").addEventListener("click", async () => {
  const dev = DEVICE;
  try {
    let { check } = await api("/api/phones/check", { body: {} });
    while (check?.running && DEVICE === dev) {
      renderCheck({ phone_lines: true, check });
      await new Promise((r) => setTimeout(r, 1000));
      ({ check } = await api("/api/phones/check"));
    }
    if (DEVICE === dev) await loadExtGrid();
  } catch (e) { toast(e.message, true); }
});
$("#ext-clear").addEventListener("click", async (e) => {
  if (!confirm("Forget which lines have a phone or modem on this router?")) return;
  await busy(e.target, async () => {
    await api("/api/phones/check/clear", { body: {} });
    await loadExtGrid();
  });
});

async function loadExtGrid() {
  const isRouter = deviceRole() === "router";
  $("#ext-grid-panel").style.display = isRouter ? "" : "none";
  $("#sw-dash-panel").hidden = isRouter;
  if (!isRouter) {
    $("#pri-panel").hidden = true;
    $("#recent-panel").hidden = true;
    $("#rtr-if-panel").hidden = true;
    if (deviceRole() === "switch") loadSwitchDash().catch(() => {});
    return;
  }
  if (window._rtrIfDev !== DEVICE) {   // interfaces panel: once per device
    window._rtrIfDev = DEVICE;
    loadRouterIfs().catch(() => {});
  }
  if (extBusy) return;   // a slow poll is still running — don't stack
  extBusy = true;
  let d;
  try {
    d = await api("/api/phones/status");
  } finally {
    extBusy = false;
  }
  const label = { idle: "on hook", offhook: "OFF HOOK", ringing: "RINGING",
                  connected: "connected", failed: "CALL FAILED",
                  registered: "idle", unregistered: "offline" };
  $("#ext-grid").innerHTML = d.extensions.map((x) => {
    let st = label[x.state] || x.state;
    if (x.state === "connected")
      st = (x.direction || "connected") + " " + (x.peer || "");
    if (x.state === "idle" && x.line && !x.line.device) st = "nothing heard";
    return `
    <div class="ext${x.line?.device ? " plugged" : ""} ${x.state}" data-kind="${x.kind}" data-where="${x.where || ""}"
      data-num="${x.number}" title="${x.kind} @ ${x.where} — ${x.oper} — ${lineWords(x.line)} — click to configure">
      ${deviceIcon(x.line?.device)}
      <div class="num">${x.number}</div>
      <div class="lab">${x.label || x.where}</div>
      <div class="st">${st}</div>
    </div>`;
  }).join("") || `<p class="hint">no extensions configured yet</p>`;
  $$("#ext-grid .ext").forEach((el) =>
    el.addEventListener("click", () => gotoExtension(el.dataset)));
  renderSipTrunkTile(d.sip_trunk);
  renderCheck(d);

  // trunk timeslot strip
  if (d.pri) {
    $("#pri-panel").hidden = false;
    $("#pri-name").textContent = "T1 " + d.pri.controller;
    $("#pri-grid").innerHTML = d.pri.slots.map((s) => {
      const cls = s.kind === "data" ? "data"
        : s.kind === "dchan" ? "pri dchan"
        : s.kind === "b" ? (s.busy ? "busyb" : "b") : "";
      const lab = s.kind === "data" ? "P" : s.kind === "dchan" ? "D"
        : s.kind === "b" ? (s.busy ? "●" : "B") : "";
      if (s.call) {
        // in-call slot: our line on top, far end below; the arrow points
        // from caller to callee, so inbound calls point up at us
        const inbound = s.call.dir === "in";
        const top = (inbound ? s.call.called : s.call.calling) || "?";
        const bot = (inbound ? s.call.calling : s.call.called) || "?";
        const t = `timeslot ${s.n} — ${s.call.calling || "?"} to ${s.call.called || "?"}`
          + (inbound ? " (inbound)" : s.call.dir === "out" ? " (outbound)" : "")
          + (s.call.dur ? ` — ${s.call.dur}` : "");
        return `<div class="slot busyb call" title="${t}">
          <small class="cnum${top.length > 6 ? " long" : ""}">${top}</small>
          <span class="carr">${inbound ? "▲" : "▼"}</span>
          <small class="cnum${bot.length > 6 ? " long" : ""}">${bot}</small>
        </div>`;
      }
      return `<div class="slot ${cls}" title="timeslot ${s.n} — ${s.kind}${s.busy && s.kind === "b" ? " (in call)" : ""}">${s.n}<small>${lab}</small></div>`;
    }).join("");
  } else {
    $("#pri-panel").hidden = true;
  }

  // recent calls ticker
  if (d.recent && d.recent.length) {
    $("#recent-panel").hidden = false;
    $("#recent-list").innerHTML = d.recent.map((c) => `
      <div class="recent-row">
        <span class="t">${(c.when || c.setup_time || "").slice(0, 24)}</span>
        <span class="n">${c.caller || "?"} → ${c.called || "?"}</span>
        <span class="${c.answered ? "ok" : "bad"}">${c.answered
          ? Math.floor(c.duration_sec / 60) + ":" + String(c.duration_sec % 60).padStart(2, "0")
            + "  $" + c.charge.toFixed(2)
          : "no answer"}</span>
      </div>`).join("");
  } else {
    $("#recent-panel").hidden = true;
  }
}
function extTick() {
  const dashActive = $("#tab-dashboard").classList.contains("active");
  // fast auto-refresh is for the router's live extension states; the switch
  // overview is a heavier pull and refreshes on open / via its ⟳ button
  if (dashActive && !document.hidden && $("#ext-auto").checked && DEVICE
      && deviceRole() === "router")
    loadExtGrid().catch(() => {});
}
$("#ext-refresh").addEventListener("click", (e) => busy(e.target, loadExtGrid));

// ---------- link state: notice cables being pulled ----------
// The interface tiles used to be read once when the dashboard opened, so a
// link that dropped afterwards still showed green. This polls one cheap
// command, updates the tiles, and shouts when something changes state.
let LINK_CURSOR = 0, LINK_BUSY = false;
const LINK_WORDS = { up: "came UP", down: "went DOWN",
                     shutdown: "was shut down", "no-shutdown": "was re-enabled",
                     removed: "was removed" };
function linkAge(ts) {
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 60) return s + "s ago";
  if (s < 3600) return Math.round(s / 60) + "m ago";
  return Math.round(s / 3600) + "h ago";
}
function renderLinkEvents(events) {
  if (!events.length && !$("#ev-list").children.length) return;
  const rows = events.map((e) => `
    <div class="recent-row">
      <span class="t">${new Date(e.at * 1000).toLocaleTimeString()}</span>
      <span class="n">${e.device_name || e.device} — <b>${e.interface}</b>${e.ip ? " (" + e.ip + ")" : ""}</span>
      <span class="${e.up ? "ok" : "bad"}">${LINK_WORDS[e.kind] || (e.up ? "came UP" : "went DOWN")} · ${linkAge(e.at)}</span>
    </div>`).join("");
  $("#ev-list").insertAdjacentHTML("afterbegin", rows);
  while ($("#ev-list").children.length > 60) $("#ev-list").lastElementChild.remove();
  $("#events-panel").hidden = false;
  $("#ev-count").textContent = $("#ev-list").children.length + " event(s)";
}
async function linkTick() {
  if (LINK_BUSY || !DEVICE || document.hidden) return;
  if (!$("#tab-dashboard").classList.contains("active")) return;
  if (["unifi", "tc", "pbx"].includes(deviceRole())) return;   // no IOS interfaces
  LINK_BUSY = true;
  try {
    const d = await api("/api/linkstate?since=" + LINK_CURSOR);
    if (!d.ok) return;
    LINK_CURSOR = d.cursor;
    // repaint the router interface tiles from the fresh sample
    if (RTR_IFS.length) {
      RTR_IFS.forEach((i) => {
        const st = d.interfaces[i.name];
        if (!st) return;
        i.oper = st.oper;
        i.live_ip = st.ip;
      });
      const grid = $("#rtr-if-grid");
      if (grid) $$("#rtr-if-grid .port[data-ri]").forEach((el) => {
        const i = RTR_IFS[Number(el.dataset.ri)];
        const st = d.interfaces[i.name];
        if (!st) return;
        el.className = "port " + (i.shutdown ? "shut" : st.up ? "up" : "down");
        const pd = el.querySelector(".pd");
        if (pd) pd.textContent = i.description || (i.shutdown ? "SHUTDOWN" : st.oper);
      });
    }
    if (d.events.length) {
      const ev = await api("/api/linkstate/events?since=" +
                           (d.events[0].n - 1));
      renderLinkEvents(ev.events || []);
      d.events.forEach((e) =>
        toast(`${e.interface} ${LINK_WORDS[e.kind] || (e.up ? "came UP" : "went DOWN")}`,
              !e.up));
    }
  } catch { /* a poll failure is not worth a popup */ }
  finally { LINK_BUSY = false; }
}
setInterval(linkTick, 10000);
$("#ev-clear").addEventListener("click", (e) =>
  busy(e.target, async () => {
    await api("/api/linkstate/clear", { body: {} });
    $("#ev-list").innerHTML = "";
    $("#events-panel").hidden = true;
  })
);

// ---------- IVR ----------
let IVR = { media: [], apps: [], numbers: [] };
async function loadIvr() {
  const d = await api("/api/ivr");
  IVR = d;
  $("#ivr-flash-free").textContent = d.flash_free != null
    ? (d.flash_free / 1024 / 1024).toFixed(1) + " MB flash free" : "";
  $("#ivr-files tbody").innerHTML = d.media.map((f) => `<tr>
    <td><input type="checkbox" class="ivr-sel" value="${f.name}" ${f.on_flash ? "" : "checked"}></td>
    <td>${f.name}</td><td>${(f.size / 1024).toFixed(1)}k</td>
    <td class="mono">flash:${f.flash_path}</td>
    <td>${f.on_flash ? "✓" : "—"}</td></tr>`).join("")
    || `<tr><td colspan="5">media folder is empty</td></tr>`;
  $("#ivr-apps tbody").innerHTML = d.apps.map((a) => `<tr>
    <td>${a.name}</td><td class="mono">${a.script}</td>
    <td class="mono">${Object.entries(a.params).map(([k, v]) => k + "=" + v).join(" ")}
        ${a.paramspaces.english ? '<span class="flag">english</span>' : ""}
        ${a.missing.length ? `<div class="bad">not on this router: ${a.missing.map((f) => esc(f.path)).join(", ")}. Callers hear nothing.
          ${a.missing.some((f) => f.name) ? `<button class="small" data-iacopy="${esc(a.name)}">copy to the router</button>` : ""}</div>` : ""}</td>
    <td><button class="small" data-iareload="${a.name}">reload</button>
        <button class="small danger" data-iadel="${a.name}">del</button></td>
  </tr>`).join("") || `<tr><td colspan="4">no applications configured</td></tr>`;
  $("#ivr-nums tbody").innerHTML = d.numbers.map((n) => `<tr>
    <td>${n.number}</td><td>${n.service}</td><td>${n.tag}</td>
    <td><button class="small danger" data-indel="${n.number}">del</button></td>
  </tr>`).join("") || `<tr><td colspan="4">no IVR numbers</td></tr>`;

  const tcl = d.media.filter((f) => f.name.endsWith(".tcl"));
  const audio = d.media.filter((f) => f.name.endsWith(".au") && !f.name.startsWith("en/"));
  $("#ia-script").innerHTML = tcl.map((f) => `<option>${f.flash_path}</option>`).join("");
  $("#ia-audio").innerHTML = `<option value="">(none — script has its own logic)</option>` +
    audio.map((f) => `<option>flash:/${f.flash_path}</option>`).join("");
  $("#in-service").innerHTML = d.apps.map((a) => `<option>${a.name}</option>`).join("");

  $$("#ivr-apps [data-iadel]").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!confirm(`Remove application ${b.dataset.iadel}?`)) return;
      try {
        await api("/api/ivr/app", { body: { delete: true, app: { name: b.dataset.iadel, script: "x.tcl" } } });
        toast("application removed");
        await loadIvr();
      } catch (e) { toast(e.message, true); }
    }));
  $$("#ivr-apps [data-iacopy]").forEach((b) =>
    b.addEventListener("click", () => busy(b, async () => {
      const files = IVR.apps.find((a) => a.name === b.dataset.iacopy).missing.map((f) => f.name).filter(Boolean);
      const r = await api("/api/ivr/push", { body: { files } });
      if (r.errors.length) return toast(r.errors.map((x) => `${x.file}: ${x.output}`).join("; "), true);
      await api("/api/ivr/reload", { body: { app: b.dataset.iacopy } });
      toast(`${r.pushed.length} file(s) copied, ${b.dataset.iacopy} is ready`);
      await loadIvr();
    }).catch(() => {})));
  $$("#ivr-apps [data-iareload]").forEach((b) =>
    b.addEventListener("click", () =>
      busy(b, async () => {
        await api("/api/ivr/reload", { body: { app: b.dataset.iareload } });
        toast(b.dataset.iareload + " script reloaded");
      })));
  $$("#ivr-nums [data-indel]").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!confirm(`Unassign number ${b.dataset.indel}?`)) return;
      try {
        await api("/api/ivr/number", { body: { delete: true, number: b.dataset.indel } });
        toast("number unassigned");
        await loadIvr();
      } catch (e) { toast(e.message, true); }
    }));
}
$("#ivr-selall").addEventListener("change", (e) =>
  $$(".ivr-sel").forEach((c) => (c.checked = e.target.checked)));
$("#ivr-push").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const files = $$(".ivr-sel:checked").map((c) => c.value);
    if (!files.length) return toast("select some files", true);
    const r = await api("/api/ivr/push", { body: { files } });
    $("#ivr-files-out").hidden = false;
    $("#ivr-files-out").textContent =
      "pushed: " + (r.pushed.join(", ") || "(none)") +
      (r.errors.length ? "\n\nERRORS:\n" +
        r.errors.map((x) => x.file + ": " + x.output).join("\n") : "");
    toast(r.errors.length ? "some pushes failed" : `${r.pushed.length} file(s) on router`,
          !!r.errors.length);
    await loadIvr();
  })
);
$("#ivr-upload-btn").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const inp = $("#ivr-upload");
    if (!inp.files.length) return toast("choose a file first", true);
    const fd = new FormData();
    fd.append("file", inp.files[0]);
    const resp = await fetch("/api/ivr/upload", { method: "POST", body: fd });
    const r = await resp.json();
    if (!resp.ok) throw new Error(r.error);
    toast(r.name + (r.converted ? " (converted to .au)" : "") + " added to media folder");
    inp.value = "";
    await loadIvr();
  })
);
$("#ia-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const app = { name: $("#ia-name").value.trim(),
                  script: $("#ia-script").value,
                  english: $("#ia-english").checked, params: {} };
    if ($("#ia-audio").value) app.params["playback-file"] = $("#ia-audio").value;
    const r = await api("/api/ivr/app", { body: { app } });
    $("#ivr-out").hidden = false;
    $("#ivr-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n") : "✓ applied") +
      (r.copied?.length ? "\ncopied to the router: " + r.copied.join(", ") : "");
    toast(r.errors.length ? "applied with errors" : "application saved", !!r.errors.length);
    await loadIvr();
  })
);
$("#in-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/ivr/number", { body: {
      number: $("#in-number").value.trim(), service: $("#in-service").value } });
    toast(r.errors.length ? "errors assigning number" : "number assigned", !!r.errors.length);
    await loadIvr();
  })
);

// ---------- security ----------
async function loadSecurity() {
  const d = await api("/api/security");
  $("#sec-dev").textContent = d.device;
  const a = d.audit;
  const card = (k, ok, good, bad) =>
    `<div class="card"><div class="k">${k}</div>
     <div class="v" style="font-size:15px;color:${ok ? "var(--green)" : "var(--red)"}">${ok ? good : bad}</div></div>`;
  $("#sec-audit").innerHTML =
    card("Enable secret", a.enable_secret, "set", "missing") +
    card("Password encryption", a.password_encryption, "on", "off") +
    card("SSH", a.ssh_enabled, "enabled", "off") +
    card("Telnet", !a.telnet_enabled, "closed", "open") +
    card("HTTP server", !a.http_server, "off", "on") +
    card("VTY ACL", a.vty_has_access_class, "applied", "none") +
    card("MOTD banner", a.banner, "set", "none");
  $("#sec-domain").value = a.domain_name || "";
  const host = d.host || "";
  $("#sec-ssh-snippet").textContent =
`Host ${host || "<device-ip>"}
  KexAlgorithms +diffie-hellman-group1-sha1,diffie-hellman-group14-sha1
  HostKeyAlgorithms +ssh-rsa
  PubkeyAcceptedAlgorithms +ssh-rsa`;
  $("#sec-encrypt").checked = a.password_encryption;
  $("#sec-nohttp").checked = !a.http_server;
}
function secOut(r) {
  $("#sec-out").hidden = false;
  $("#sec-out").textContent = r.commands.join("\n") + "\n\n" +
    (r.errors?.length
      ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
      : "✓ applied");
  toast(r.errors?.length ? "applied with errors" : "security change applied",
        !!r.errors?.length);
}
$("#sec-ssh-copy").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("#sec-ssh-snippet").textContent);
    toast("copied — paste into ~/.ssh/config");
  } catch (e) {
    toast("couldn't access clipboard — select & copy manually", true);
  }
});
$("#sec-pw-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const what = {
      enable_secret: $("#sec-enable").value,
      vty_password: $("#sec-vty").value,
      console_password: $("#sec-con").value,
      use_local_login: $("#sec-locallogin").checked,
    };
    if ($("#sec-user").value.trim())
      what.local_user = { name: $("#sec-user").value.trim(),
                          password: $("#sec-userpw").value };
    secOut(await api("/api/security/apply", { body: { section: "passwords", what } }));
    ["#sec-enable", "#sec-vty", "#sec-con", "#sec-userpw"].forEach((s) => { $(s).value = ""; });
    await loadSecurity();
  })
);
$("#sec-ssh-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if ($("#sec-transport").value === "ssh" &&
        !confirm("SSH-only will close telnet. Is the app already set to use ssh transport for this device?")) return;
    secOut(await api("/api/security/apply", { body: { section: "ssh",
      domain: $("#sec-domain").value.trim(),
      modulus: Number($("#sec-modulus").value),
      transport: $("#sec-transport").value } }));
    await loadSecurity();
  })
);
$("#sec-acl-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const subnets = $("#sec-subnets").value.split(",").map((s) => s.trim()).filter(Boolean);
    if (!confirm("Applying a vty ACL can cut off this app if its subnet isn't listed. Continue?")) return;
    secOut(await api("/api/security/apply", { body: { section: "acl", subnets } }));
    await loadSecurity();
  })
);
$("#sec-acl-remove").addEventListener("click", (e) =>
  busy(e.target, async () => {
    secOut(await api("/api/security/apply", { body: { section: "acl", remove: true } }));
    await loadSecurity();
  })
);
$("#sec-harden-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    secOut(await api("/api/security/apply", { body: { section: "harden", opts: {
      password_encryption: $("#sec-encrypt").checked,
      disable_http: $("#sec-nohttp").checked,
      banner: $("#sec-banner").value.trim() } } }));
    await loadSecurity();
  })
);
// ---------- colour theme (this browser's own choice; theme.js applies it first) ----------
$("#theme-select").value = document.documentElement.getAttribute("data-theme") || "dark";
$("#theme-select").addEventListener("change", (e) => {
  document.documentElement.setAttribute("data-theme", e.target.value);
  try { localStorage.setItem("retro_theme", e.target.value); } catch {}
});
// the header + tabs are sticky; anything scrolled into view needs to clear
// them, and their height changes when the tab row wraps
new ResizeObserver(([e]) => document.documentElement.style.setProperty(
  "--topbar-h", Math.ceil(e.target.getBoundingClientRect().height) + "px")).observe($("#topbar"));

// ---------- billing ----------
function fmtDur(sec) {
  const m = Math.floor(sec / 60), s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}
let CDR_CALLS = [];
async function loadBilling() {
  const d = await api("/api/cdr");
  CDR_CALLS = d.calls;
  $("#bill-rate").value = d.rate_per_minute;
  $("#bill-company").value = d.company;
  $("#bill-title").value = d.title;
  $("#cdr-auto").checked = !!d.autopoll.enabled;
  $("#cdr-interval").value = d.autopoll.interval_sec;
  $("#bill-total").textContent = `total: $${d.total_charge.toFixed(2)} (${d.calls.length} calls)`;
  renderCdrTable();
}
function renderCdrTable() {
  const calls = $("#cdr-hide-unanswered").checked
    ? CDR_CALLS.filter((c) => c.answered) : CDR_CALLS;
  $("#cdr-table tbody").innerHTML = calls.map((c) => `<tr>
    <td>${c.caller || "?"}</td><td>${c.called || "?"}</td>
    <td>${c.when || c.setup_time || ""}</td>
    <td>${fmtDur(c.duration_sec)}</td>
    <td>${c.answered ? "answered" : "no answer"}</td>
    <td>${c.billable_minutes}</td>
    <td>$${c.charge.toFixed(2)}</td>
    <td>${c.ports.join(" ")}</td>
  </tr>`).join("") || `<tr><td colspan="8">no calls collected yet — hit &#8595; Pull call logs now</td></tr>`;
}
$("#cdr-hide-unanswered").addEventListener("change", renderCdrTable);
$("#cdr-poll").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/cdr/poll", { body: {} });
    toast(`pulled call history — ${r.new_legs} new leg(s)`);
    await loadBilling();
  })
);
$("#cdr-clear").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if (!confirm("Clear all collected billing records?")) return;
    await api("/api/cdr/clear", { body: {} });
    await loadBilling();
  })
);
$("#bill-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    await api("/api/settings", { body: {
      billing: { rate_per_minute: Number($("#bill-rate").value) || 0,
                 company: $("#bill-company").value.trim() || "N9TAX TELEPHONE COMPANY",
                 title: $("#bill-title").value.trim() || "STATEMENT OF CHARGES" },
      cdr_autopoll: { enabled: $("#cdr-auto").checked,
                      interval_sec: Number($("#cdr-interval").value) || 60 },
    }});
    toast("billing settings saved");
    await loadBilling();
  })
);
$("#bill-gen").addEventListener("click", () => {
  const nums = $("#bill-numbers").value.trim();
  if (!nums) return toast("enter a number or range first", true);
  window.open("/api/cdr/bill?numbers=" + encodeURIComponent(nums), "_blank");
});
$("#active-refresh").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/cdr/active");
    $("#active-out").textContent = r.output || "(no active calls)";
  })
);

// ---------- console ----------
let CONSOLE_PROMPT = null;     // the device's prompt after the last command; follows conf t / end
async function sendConsole() {
  const cmd = $("#console-input").value.trim();
  if (!cmd) return;
  const out = $("#console-out");
  out.textContent += `\n${$("#console-prompt").textContent} ${cmd}\n`;
  $("#console-input").value = "";
  try {
    const r = await api("/api/command", { body: { command: cmd } });
    out.textContent += r.output + "\n";
    if (r.prompt) $("#console-prompt").textContent = CONSOLE_PROMPT = r.prompt;
  } catch (e) {
    out.textContent += "! " + e.message + "\n";
  }
  out.scrollTop = out.scrollHeight;
}
$("#console-send").addEventListener("click", sendConsole);
$("#console-input").addEventListener("keydown", (e) => { if (e.key === "Enter") sendConsole(); });

// ---------- raw config (view + live edit) ----------
async function loadRaw() {
  $("#raw-config").textContent = await api("/api/config/raw");
}
function cfgEditMode(on) {
  $("#raw-config").hidden = on;
  $("#raw-editor").hidden = !on;
  $("#cfg-hint").hidden = !on;
  $("#cfg-edit").hidden = on;
  $("#cfg-preview").hidden = !on;
  $("#cfg-apply").hidden = !on;
  $("#cfg-cancel").hidden = !on;
}
let CFG_BASE = "";                                   // the text an edit began with
$("#cfg-edit").addEventListener("click", () => {
  CFG_BASE = $("#raw-editor").value = $("#raw-config").textContent;
  cfgEditMode(true);
});
$("#cfg-cancel").addEventListener("click", () => cfgEditMode(false));

function termLine(text, cls) {
  const t = $("#cfg-term");
  $("#cfg-term-panel").hidden = false;
  const span = document.createElement("span");
  if (cls) span.className = cls;
  span.textContent = text + "\n";
  t.appendChild(span);
  t.scrollTop = t.scrollHeight;
}
async function playTerminal(results, hostname) {
  for (const r of results) {
    termLine((hostname || "router") + "(config)# " + r.command, "prm");
    if (r.output && r.output.trim())
      termLine(r.output.trim(),
               r.output.trim().startsWith("%") ? "err" : "");
    await new Promise((res) => setTimeout(res, 90));
  }
}

$("#cfg-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/config/edit", { body: {
      config: $("#raw-editor").value, base: CFG_BASE, preview: true } });
    $("#cfg-term").textContent = "";
    if (!r.commands.length) { termLine("(no changes detected)"); return; }
    r.warnings.concat(r.ask || []).forEach((w) => termLine("! " + w, "err"));
    termLine("--- would apply " + r.commands.length + " command(s): ---");
    r.commands.forEach((c) => termLine(c, "prm"));
  })
);
$("#cfg-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if (!confirm("Apply your edits to the running config now?")) return;
    const edit = { config: $("#raw-editor").value, base: CFG_BASE };
    let r = await api("/api/config/edit", { body: edit });
    if (r.ask?.length && !r.results) {
      if (!confirm("NOTHING IS SENT YET. This could cut the app off from the device or leave ports dead:\n\n" + r.ask.join("\n") + "\n\nSend it anyway?")) {
        $("#cfg-term").textContent = "";
        r.ask.forEach((w) => termLine("! " + w, "err"));
        return termLine("--- nothing was sent ---");
      }
      r = await api("/api/config/edit", { body: { ...edit, force: true } });
    }
    $("#cfg-term").textContent = "";
    r.warnings.forEach((w) => termLine("! " + w, "err"));
    if (!r.commands.length) { termLine("(no changes detected)"); return; }
    await playTerminal(r.results, ($("#console-prompt").textContent || "").replace("#", ""));
    termLine(r.errors.length
      ? "--- finished with " + r.errors.length + " error(s) — review above ---"
      : "--- all " + r.commands.length + " command(s) accepted ---",
      r.errors.length ? "err" : "");
    toast(r.errors.length ? "applied with errors — see terminal" : "config edits applied",
          !!r.errors.length);
    cfgEditMode(false);
    await loadRaw();
  })
);

// ---------- ethernet (router) ----------
async function loadEthernet() {
  const d = await api("/api/ethernet");
  ETH_IFACES = d.interfaces;
  const rows = ETH_IFACES.map((i) => {
    const ip = i.ip ? `${i.ip.address}${i.ip.mask ? " " + i.ip.mask : ""}`
      : i.ip_unnumbered ? `unnumbered ${i.ip_unnumbered}` : "";
    const link = i.shutdown ? "admin down" : (i.oper || "");
    return `<tr>
      <td>${i.name}</td><td>${ip}</td>
      <td>${i.dot1q ? i.dot1q + (i.dot1q_native ? " (native)" : "") : ""}</td>
      <td>${i.description || ""}</td>
      <td>${link}</td>
      <td>
        <button class="small" data-ethedit="${i.name}">edit</button>
        ${i.is_subif ? `<button class="small danger" data-ethdel="${i.name}">del</button>` : ""}
      </td></tr>`;
  }).join("");
  $("#eth-table tbody").innerHTML = rows || `<tr><td colspan="6">none</td></tr>`;
  $$("#eth-table [data-ethedit]").forEach((b) =>
    b.addEventListener("click", () =>
      openIfaceEditor(ETH_IFACES.find((i) => i.name === b.dataset.ethedit))));
  $$("#eth-table [data-ethdel]").forEach((b) =>
    b.addEventListener("click", () => deleteSubif(b.dataset.ethdel)));
  const parents = ETH_IFACES.filter((i) =>
    !i.is_subif && /^(Gigabit|Fast)?Ethernet/i.test(i.name));
  $("#sub-parent").innerHTML = parents.map((i) => `<option>${i.name}</option>`).join("");
}

function subifFromForm() {
  return {
    action: "subif_create",
    parent: $("#sub-parent").value,
    vlan: Number($("#sub-vlan").value),
    ip: $("#sub-ip").value.trim(),
    mask: $("#sub-mask").value.trim() || "255.255.255.0",
    description: $("#sub-desc").value.trim(),
    native: $("#sub-native").checked,
  };
}
$("#sub-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/ethernet/preview", { body: subifFromForm() });
    $("#eth-preview-out").hidden = false;
    $("#eth-preview-out").textContent = r.commands.join("\n");
  })
);
$("#sub-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/ethernet/apply", { body: subifFromForm() });
    $("#eth-preview-out").hidden = false;
    $("#eth-preview-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length
        ? "ERRORS:\n" + r.errors.map((x) => x.command + "\n  " + x.output).join("\n")
        : "✓ created");
    toast(r.errors.length ? "applied with errors" : "subinterface created", !!r.errors.length);
    await loadEthernet();
  })
);
async function deleteSubif(name) {
  if (!confirm(`Delete subinterface ${name}?`)) return;
  try {
    await api("/api/ethernet/apply", { body: { action: "subif_delete", name } });
    toast(`${name} removed`);
    await loadEthernet();
  } catch (e) { toast(e.message, true); }
}
function openIfaceEditor(i) {
  EDITING_IFACE = i;
  $("#eth-editor").hidden = false;
  $("#eth-editor-title").textContent = "Edit " + i.name;
  $("#ei-ip").value = i.ip && i.ip.address !== "dhcp" ? i.ip.address : "";
  $("#ei-mask").value = i.ip ? i.ip.mask || "" : "";
  $("#ei-clearip").checked = false;
  $("#ei-desc").value = i.description || "";
  $("#ei-shut").checked = !!i.shutdown;
  $("#eth-editor").scrollIntoView({ behavior: "smooth" });
}
$("#ei-cancel").addEventListener("click", () => ($("#eth-editor").hidden = true));
$("#ei-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const op = {
      action: "iface_update", name: EDITING_IFACE.name,
      description: $("#ei-desc").value.trim(),
      shutdown: $("#ei-shut").checked,
    };
    if ($("#ei-clearip").checked) op.clear_ip = true;
    else if ($("#ei-ip").value.trim()) {
      op.ip = $("#ei-ip").value.trim();
      op.mask = $("#ei-mask").value.trim() || "255.255.255.0";
    }
    const r = await api("/api/ethernet/apply", { body: op });
    toast(r.errors.length ? "applied with errors" : "interface updated" + shutNote(r), !!r.errors.length);
    $("#eth-editor").hidden = true;
    await loadEthernet();
  })
);

// ---------- switch ports ----------
function swRow(p, idx) {
  const dot = { connected: "🟢", notconnect: "⚪", disabled: "🔴",
                "err-disabled": "🟠" }[p.status] || "⚪";
  const isAccess = /^\d+$/.test(p.vlan);
  const poeSel = p.poe_admin !== undefined ? `
    <select data-swf="poe" data-idx="${idx}">
      <option value="" ${!p.poe_admin ? "selected" : ""}></option>
      <option ${p.poe_admin === "auto" ? "selected" : ""}>auto</option>
      <option ${p.poe_admin === "never" ? "selected" : ""}>never</option>
      <option ${p.poe_admin === "static" ? "selected" : ""}>static</option>
    </select>` : "—";
  return `<tr data-port="${p.port}">
    <td title="${p.status}">${dot}</td>
    <td>${p.port}</td>
    <td>${p.status}${p.poe_oper === "on" ? " ⚡" : ""}</td>
    <td><input data-swf="description" data-idx="${idx}" value="${(p.name || "").replace(/"/g, "&quot;")}" style="width:11em"></td>
    <td><input data-swf="vlan" data-idx="${idx}" value="${p.vlan}" style="width:5em"
      title="${isAccess ? "access vlan number — or 'trunk'/'all' to convert to a trunk carrying every VLAN"
                        : "trunk/routed port — a number converts it to access mode; 'all' makes the trunk carry every VLAN"}"></td>
    <td>${poeSel}</td>
    <td>${p.poe_power !== undefined ? p.poe_power.toFixed(1) + "W" : ""}</td>
    <td>${p.poe_device && p.poe_device !== "n/a" ? p.poe_device : ""}</td>
    <td><input type="checkbox" data-swf="enabled" data-idx="${idx}" ${p.status !== "disabled" ? "checked" : ""}></td>
    <td><button class="small accent" data-swapply="${idx}">apply</button></td>
  </tr>`;
}

async function loadSwitch() {
  const d = await api("/api/switch/overview");
  SW_PORTS = d.ports;
  setShut(d.port_shut);
  renderSwitchTable();
  $("#swvlan-table tbody").innerHTML = d.vlans.map((v) => `<tr>
    <td>${v.id}</td><td>${v.name}</td><td>${v.status}</td>
    <td>${v.id > 1 && v.id < 1002 ? `<button class="small danger" data-vlandel="${v.id}">del</button>` : ""}</td>
  </tr>`).join("") || `<tr><td colspan="4">no vlans</td></tr>`;
  $$("#swvlan-table [data-vlandel]").forEach((b) =>
    b.addEventListener("click", async () => {
      if (!confirm(`Delete VLAN ${b.dataset.vlandel}?`)) return;
      try {
        const gone = { id: Number(b.dataset.vlandel), delete: true }, r = await api("/api/switch/vlan", { body: gone });
        if (r.ask?.length) {
          if (!confirm("NOT DELETED YET.\n\n" + r.ask.join("\n") + "\n\nDelete it anyway?")) return;
          await api("/api/switch/vlan", { body: { ...gone, force: true } });
        }
        toast("VLAN deleted");
        await loadSwitch();
      } catch (e) { toast(e.message, true); }
    }));
}

function renderSwitchTable() {
  const f = $("#sw-filter").value.toLowerCase();
  const rows = SW_PORTS
    .map((p, idx) => ({ p, idx }))
    .filter(({ p }) => !f || JSON.stringify(p).toLowerCase().includes(f))
    .map(({ p, idx }) => swRow(p, idx)).join("");
  $("#sw-table tbody").innerHTML = rows ||
    `<tr><td colspan="10">no ports — is the switch connected? (check Devices tab)</td></tr>`;
  $$("#sw-table [data-swapply]").forEach((b) =>
    b.addEventListener("click", () => applySwitchPort(Number(b.dataset.swapply), b)));
}
$("#sw-filter").addEventListener("input", renderSwitchTable);
$("#sw-refresh").addEventListener("click", (e) => busy(e.target, loadSwitch));
// What happens to a description when its port is shut: one setting, shown here
// and in the port editors on the dashboard.
function setShut(s) {
  if (document.activeElement !== $("#sw-shutmsg")) $("#sw-shutmsg").value = s.message;
  $$(".shut-keep").forEach((b) => {
    b.checked = s.keep_old;
    b.parentElement.title = !s.message ? "Shutting a port leaves its description alone (Switch ports page)"
      : `Shutting a port writes "${s.message}" in its description. Ticked: the old one stays behind it and comes back later.`;
  });
}
async function saveShut(change) {
  const r = await api("/api/settings", { body: { port_shut: change } });
  setShut(r.settings.port_shut);
  return r;
}
$$(".shut-keep").forEach((b) => b.addEventListener("change", () =>
  saveShut({ keep_old: b.checked }).then((r) => toast(r.settings.port_shut.keep_old
    ? "shut ports keep the old description from now on" : "shut ports lose the old description from now on"))
    .catch((x) => { b.checked = !b.checked; toast(x.message, true); })));
$("#sw-shutmsg-save").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await saveShut({ message: $("#sw-shutmsg").value });
  const m = $("#sw-shutmsg").value = r.settings.port_shut.message;
  toast(m ? `shut ports get "${m}" from now on, ${r.settings.port_shut.keep_old ? "with" : "without"} the old description` : "shutting a port leaves its description alone now");
}).catch(() => {}));
// after shutting or enabling a port, when that changed its description
const shutNote = (r) => r.described == null || r.errors?.length ? ""
  : r.described ? `, description is now "${r.described}"` : ", description cleared";

async function applySwitchPort(idx, btn) {
  const p = SW_PORTS[idx];
  const row = $(`#sw-table tr[data-port="${p.port}"]`);
  const get = (f) => row.querySelector(`[data-swf="${f}"]`);
  const set = {};
  const desc = get("description").value.trim();
  if (desc !== (p.name || "")) set.description = desc;
  const vlan = get("vlan").value.trim().toLowerCase();
  if (vlan && vlan !== String(p.vlan)) {
    if (/^\d+$/.test(vlan)) {
      set.vlan = Number(vlan);
    } else if (vlan === "trunk" || vlan === "all") {
      if (p.vlan !== "trunk" &&
          !confirm(`Convert ${p.port} to a TRUNK carrying all VLANs?`)) return;
      set.mode = "trunk";
      set.allowed_vlans = "all";
    } else {
      return toast(`vlan must be a number — or type 'trunk' or 'all' to make ${p.port} a trunk carrying every VLAN`, true);
    }
  }
  const poeEl = get("poe");
  if (poeEl && poeEl.value && poeEl.value !== p.poe_admin) set.poe = poeEl.value;
  const enabled = get("enabled").checked;
  if (enabled !== (p.status !== "disabled")) set.enabled = enabled;
  if (!Object.keys(set).length) return toast("no changes on " + p.port);
  await busy(btn, async () => {
    const r = await api("/api/switch/port", { body: { port: p.port, set, keep_old: $("#sw-shutkeep").checked } });
    toast(r.errors.length
      ? p.port + ": errors — " + r.errors.map((x) => x.output).join("; ")
      : p.port + " updated" + shutNote(r), !!r.errors.length);
    if (r.trunks_updated?.length)
      toast(`vlan ${set.vlan} also allowed on trunk ${r.trunks_updated.join(", ")}`);
    await loadSwitch();
  });
}

$("#swvlan-add").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const id = Number($("#swvlan-id").value);
    if (!id) return toast("enter a VLAN id", true);
    const r = await api("/api/switch/vlan", { body: { id, name: $("#swvlan-name").value.trim() || null } });
    toast(r.errors.length ? "errors creating VLAN" : "VLAN " + id + " created", !!r.errors.length);
    await loadSwitch();
  })
);

// ---------- OSPF ----------
let OSPF_PROCS = [], OSPF_IFACES = [], OSPF_NETS = [], OSPF_SELECTED = null;

function cidrToWildcard(prefix) {
  const p = Number(prefix);
  if (!(p >= 0 && p <= 32)) return null;
  const mask = p === 0 ? 0 : (0xffffffff << (32 - p)) >>> 0;
  const wc = (~mask) >>> 0;
  return [24, 16, 8, 0].map((s) => (wc >>> s) & 255).join(".");
}

function ospfNetRow(n, idx) {
  const div = document.createElement("div");
  div.className = "alloc";
  div.innerHTML = `
    <label>Network <input data-of="network" value="${n.network || ""}" placeholder="172.24.9.0/24" style="width:11em"></label>
    <label>Wildcard <input data-of="wildcard" value="${n.wildcard || ""}" placeholder="0.0.0.255" style="width:9em"></label>
    <label>Area <input data-of="area" value="${n.area ?? "0"}" style="width:5em"></label>
    <button class="del danger small">remove</button>`;
  div.querySelectorAll("[data-of]").forEach((inp) =>
    inp.addEventListener("input", () => {
      n[inp.dataset.of] = inp.value.trim();
      if (inp.dataset.of === "network" && n.network.includes("/")) {
        const [addr, plen] = n.network.split("/");
        const wc = cidrToWildcard(plen);
        if (wc) {
          n.network = addr;
          n.wildcard = wc;
          inp.value = addr;
          div.querySelector('[data-of="wildcard"]').value = wc;
        }
      }
    }));
  div.querySelector(".del").addEventListener("click", () => {
    OSPF_NETS.splice(idx, 1);
    renderOspfNets();
  });
  return div;
}
function renderOspfNets() {
  const box = $("#ospf-nets");
  box.innerHTML = "";
  OSPF_NETS.forEach((n, i) => box.appendChild(ospfNetRow(n, i)));
  if (!OSPF_NETS.length)
    box.innerHTML = `<p class="hint">no networks — OSPF won't run on any interface</p>`;
}
$("#ospf-net-add").addEventListener("click", () => {
  OSPF_NETS.push({ network: "", wildcard: "", area: "0" });
  renderOspfNets();
});

function renderOspfIfaces(proc) {
  const passiveSet = new Set(proc?.passive_interfaces || []);
  const activeSet = new Set(proc?.no_passive_interfaces || []);
  const passiveDef = !!proc?.passive_default;
  $("#ospf-ifaces").innerHTML = OSPF_IFACES.map((name) => {
    const passive = passiveDef ? !activeSet.has(name) : passiveSet.has(name);
    return `<label class="checkbox"><input type="checkbox" data-ospfif="${name}"
      ${passive ? "checked" : ""}> ${name} <span class="hint" style="margin:0">passive</span></label>`;
  }).join("");
}

function fillOspfForm(proc) {
  OSPF_SELECTED = proc ? proc.process_id : null;
  $("#ospf-pid").value = proc ? proc.process_id : nextOspfPid();
  $("#ospf-pid").disabled = !!proc;
  $("#ospf-rid").value = proc?.router_id || "";
  $("#ospf-passive-def").checked = !!proc?.passive_default;
  OSPF_NETS = (proc?.networks || []).map((n) => ({ ...n }));
  renderOspfNets();
  renderOspfIfaces(proc);
  const red = Object.fromEntries((proc?.redistribute || []).map((r) => [r.split(" ")[0], r]));
  $("#ospf-red-conn").checked = "connected" in red;
  $("#ospf-red-static").checked = "static" in red;
  $("#ospf-definfo").checked = proc ? proc.default_information !== null : false;
  $("#ospf-definfo-always").checked = !!(proc?.default_information || "").includes("always");
  $("#ospf-preview-out").hidden = true;
}
function nextOspfPid() {
  const used = new Set(OSPF_PROCS.map((p) => p.process_id));
  let pid = 1;
  while (used.has(pid)) pid++;
  return pid;
}

// ---------- routing: table, static, eigrp, rip, bgp ----------
let BGP_NBRS = [];      // staged neighbour edits for the BGP panel

const RT_GROUP_ORDER = ["static", "connected", "ospf", "eigrp", "rip", "bgp",
                        "isis", "other"];
const RT_GROUP_TITLES = { static: "Static", connected: "Connected & local",
  ospf: "OSPF", eigrp: "EIGRP", rip: "RIP", bgp: "BGP", isis: "IS-IS",
  other: "Other" };

function maskFromLen(len) {
  const m = [];
  for (let i = 0; i < 4; i++) {
    const bits = Math.min(8, Math.max(0, len - i * 8));
    m.push(bits === 0 ? 0 : 256 - (1 << (8 - bits)));
  }
  return m.join(".");
}

function renderRouteGroups(groups) {
  const total = Object.values(groups).flat().length;
  $("#rt-summary").textContent = total + " route(s)";
  $("#rt-groups").innerHTML = RT_GROUP_ORDER
    .filter((g) => groups[g]?.length)
    .map((g) => {
      const rows = groups[g].map((r) => {
        const hops = r.hops.length ? r.hops : [{}];
        return hops.map((h, hi) => `<tr>
          ${hi === 0 ? `<td class="mono" rowspan="${hops.length}">${r.prefix}${r.default ? " ★" : ""}</td>
                        <td class="mono" rowspan="${hops.length}">${r.code}</td>` : ""}
          <td class="mono">${h.via || "direct"}</td>
          <td>${h.interface || ""}</td>
          <td class="mono">${h.via != null ? `${h.ad}/${h.metric}` : ""}</td>
          <td>${h.age || ""}</td>
          ${hi === 0 ? `<td rowspan="${hops.length}">${g !== "static" && g !== "connected"
            ? `<button class="small" data-rtpin="${r.prefix}" title="pre-fill a static route for this prefix — set AD below the protocol's to take over, or 250 as a floating fallback">pin</button>` : ""}</td>` : ""}
        </tr>`).join("");
      }).join("");
      return `<details class="rt-group" ${g === "connected" ? "" : "open"}>
        <summary><b>${RT_GROUP_TITLES[g]}</b> <span class="hint">${groups[g].length} route(s)</span></summary>
        <table class="rt-table">
          <thead><tr><th>Prefix</th><th>Code</th><th>Via</th><th>Interface</th><th>AD/metric</th><th>Age</th><th></th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </details>`;
    }).join("") || `<p class="hint">no routes parsed</p>`;
  $$("#rt-groups [data-rtpin]").forEach((b) =>
    b.addEventListener("click", () => {
      const [net, len] = b.dataset.rtpin.split("/");
      $("#sr-net").value = net;
      $("#sr-mask").value = maskFromLen(Number(len ?? 32));
      $("#sr-form").scrollIntoView({ behavior: "smooth", block: "center" });
      $("#sr-nh").focus();
      toast("static form pre-filled — pick a next hop and an AD");
    }));
}

async function loadRoutingTable() {
  const d = await api("/api/routing/table");
  renderRouteGroups(d.groups || {});
  $("#rt-out").textContent = d.route_table || "—";
  $("#rt-protocols").textContent = d.protocols || "—";
}
$("#rt-refresh").addEventListener("click", (e) =>
  busy(e.target, async () => { await loadRoutingTable(); await loadPathTuning(); }));

// ---------- path tuning: bandwidth / delay / ospf cost ----------
async function loadPathTuning() {
  const d = await api("/api/routing/metrics");
  $("#pt-table tbody").innerHTML = (d.interfaces || []).map((i, n) => `<tr data-pt="${n}">
    <td class="mono">${i.interface}${i.description ? `<div class="hint">${i.description}</div>` : ""}</td>
    <td class="mono">${i.ip || ""}</td>
    <td class="${i.oper === "up" ? "ok" : "bad"}">${i.shutdown ? "shut" : i.oper}</td>
    <td><input class="mono pt-bw" value="${i.bandwidth_kbit ?? ""}" style="width:7em"></td>
    <td><input class="mono pt-dly" value="${i.delay_usec ?? ""}" style="width:7em"></td>
    <td>${i.ospf ? `<input class="mono pt-cost" value="${i.ospf_cost ?? ""}" style="width:5em">`
                 : `<span class="hint" title="interface is not in OSPF">—</span>`}</td>
    <td><button class="small accent" data-ptapply="${i.interface}">Apply</button></td>
  </tr>`).join("") || `<tr><td colspan="7">no routed interfaces</td></tr>`;
  $$("#pt-table [data-ptapply]").forEach((b) =>
    b.addEventListener("click", () => busy(b, async () => {
      const tr = b.closest("tr");
      const body = { interface: b.dataset.ptapply };
      const bw = tr.querySelector(".pt-bw").value.trim();
      const dly = tr.querySelector(".pt-dly").value.trim();
      body.bandwidth_kbit = bw ? Number(bw) : null;
      body.delay_usec = dly ? Number(dly) : null;
      const cost = tr.querySelector(".pt-cost");
      if (cost) body.ospf_cost = cost.value.trim() ? Number(cost.value) : null;
      const r = await api("/api/routing/metrics", { body });
      $("#pt-out").hidden = false;
      $("#pt-out").textContent = r.commands.join("\n") + "\n\n" +
        (r.errors?.length ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
          : "✓ applied" + (r.warnings?.length ? "\n! " + r.warnings.join("\n! ") : ""));
      toast(r.errors?.length ? "apply failed" : `${b.dataset.ptapply} tuned`, !!r.errors?.length);
      if (!r.errors?.length) { await loadPathTuning(); loadRoutingTable().catch(() => {}); }
    })));
}

// ---------- static routes: add, edit, delete ----------
let SR_EDITING = null;    // the original route while a row is being edited

function srSetEditing(route) {
  SR_EDITING = route;
  $("#sr-net").value = route ? route.network : $("#sr-net").value;
  if (route) {
    $("#sr-mask").value = route.mask;
    $("#sr-iface").value = route.interface || "";
    $("#sr-nh").value = route.next_hop || "";
    $("#sr-ad").value = route.distance || "";
    $("#sr-name").value = route.name || "";
  }
  $("#sr-add").textContent = route ? "Save changes" : "Add route";
  $("#sr-cancel").hidden = !route;
}

function renderStatics(routes) {
  $("#static-table tbody").innerHTML = routes.map((r, i) => `<tr>
    <td class="mono">${r.network}</td><td class="mono">${r.mask}</td>
    <td>${r.interface || ""}</td><td class="mono">${r.next_hop || ""}</td>
    <td>${r.distance || 1}</td><td>${r.name || ""}</td>
    <td><button class="small" data-sredit="${i}">edit</button>
        <button class="small danger" data-srdel="${i}">del</button></td>
  </tr>`).join("") || `<tr><td colspan="7">no static routes</td></tr>`;
  $$("#static-table [data-sredit]").forEach((b) =>
    b.addEventListener("click", () => {
      srSetEditing(routes[Number(b.dataset.sredit)]);
      $("#sr-form").scrollIntoView({ behavior: "smooth", block: "center" });
    }));
  $$("#static-table [data-srdel]").forEach((b) =>
    b.addEventListener("click", () => busy(b, async () => {
      const r = routes[Number(b.dataset.srdel)];
      if (!confirm(`Remove static route ${r.network} ${r.mask}?\n\n${r.raw}`)) return;
      const res = await api("/api/routing/static",
        { body: { routes: [{ ...r, delete: true }] } });
      toast(res.errors?.length ? "delete failed" : "route removed", !!res.errors?.length);
      await loadRouting();
    })));
}
$("#sr-cancel").addEventListener("click", () => {
  srSetEditing(null);
  ["#sr-net", "#sr-mask", "#sr-iface", "#sr-nh", "#sr-ad", "#sr-name"]
    .forEach((s) => ($(s).value = ""));
});
$("#sr-add").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const route = {
      network: $("#sr-net").value.trim(), mask: $("#sr-mask").value.trim(),
      interface: $("#sr-iface").value.trim(), next_hop: $("#sr-nh").value.trim(),
      distance: Number($("#sr-ad").value) || undefined,
      name: $("#sr-name").value.trim() || undefined,
    };
    // an edit is a delete of the old line plus an add of the new one,
    // applied together so the prefix never disappears from the table
    const routes = SR_EDITING ? [{ ...SR_EDITING, delete: true }, route]
                              : [route];
    const r = await api("/api/routing/static", { body: { routes } });
    $("#sr-out").hidden = false;
    $("#sr-out").textContent = r.commands.join("\n") +
      (r.errors?.length ? "\n\nERRORS:\n" + r.errors.map((x) => x.output).join("\n") : "\n\n✓ applied");
    if (!r.errors?.length) {
      srSetEditing(null);
      ["#sr-net", "#sr-mask", "#sr-iface", "#sr-nh", "#sr-ad", "#sr-name"]
        .forEach((s) => ($(s).value = ""));
      await loadRouting();
    }
  })
);

function protoBody(kind, del) {
  const lines = (sel) => $(sel).value.split("\n").map((s) => s.trim()).filter(Boolean);
  if (kind === "eigrp") return {
    asn: $("#eig-asn").value.trim(), delete: del,
    router_id: $("#eig-rid").value.trim(),
    no_auto_summary: $("#eig-noauto").checked,
    networks: lines("#eig-nets"), redistribute: lines("#eig-redist") };
  if (kind === "rip") return {
    delete: del, version: $("#rip-ver").value,
    no_auto_summary: $("#rip-noauto").checked,
    networks: lines("#rip-nets"), redistribute: lines("#rip-redist") };
  return {
    asn: $("#bgp-asn").value.trim(), delete: del,
    router_id: $("#bgp-rid").value.trim(), neighbors: BGP_NBRS,
    networks: lines("#bgp-nets"), redistribute: lines("#bgp-redist") };
}
function wireProto(kind, prefix) {
  const out = `#${prefix}-out`;
  $(`#${prefix}-preview`).addEventListener("click", (e) =>
    busy(e.target, async () => {
      const r = await api(`/api/routing/${kind}`, { body: { ...protoBody(kind, false), preview: true } });
      $(out).hidden = false;
      $(out).textContent = (r.warnings?.length ? "! " + r.warnings.join("\n! ") + "\n\n" : "")
        + (r.commands.join("\n") || "(no changes)");
    }));
  $(`#${prefix}-apply`).addEventListener("click", (e) =>
    busy(e.target, async () => {
      const r = await api(`/api/routing/${kind}`, { body: protoBody(kind, false) });
      $(out).hidden = false;
      $(out).textContent = r.commands.join("\n") + "\n\n" +
        (r.errors?.length ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
                          : "✓ applied");
      toast(r.errors?.length ? "applied with errors" : kind.toUpperCase() + " applied", !!r.errors?.length);
      await loadRouting();
    }));
  $(`#${prefix}-delete`).addEventListener("click", (e) =>
    busy(e.target, async () => {
      if (!confirm(`Delete the ${kind.toUpperCase()} process entirely?`)) return;
      const r = await api(`/api/routing/${kind}`, { body: protoBody(kind, true) });
      toast(r.errors?.length ? "delete failed" : kind.toUpperCase() + " removed", !!r.errors?.length);
      await loadRouting();
    }));
}
wireProto("eigrp", "eig");
wireProto("rip", "rip");
wireProto("bgp", "bgp");

function renderBgpNbrs() {
  $("#bgp-nbr-table tbody").innerHTML = BGP_NBRS.filter((n) => !n.delete)
    .map((n, i) => `<tr>
      <td class="mono">${n.ip}</td><td>${n.remote_as}</td><td>${n.description || ""}</td>
      <td><button class="small danger" data-bgpdel="${n.ip}">remove</button></td>
    </tr>`).join("") || `<tr><td colspan="4">no neighbours</td></tr>`;
  $$("#bgp-nbr-table [data-bgpdel]").forEach((b) =>
    b.addEventListener("click", () => {
      const nb = BGP_NBRS.find((x) => x.ip === b.dataset.bgpdel);
      if (nb) nb.delete = true;      // applied on the next Apply
      renderBgpNbrs();
      toast("neighbour staged for removal — hit Apply BGP");
    }));
}
$("#bgp-nadd").addEventListener("click", () => {
  const ip = $("#bgp-nip").value.trim(), as = $("#bgp-nas").value.trim();
  if (!ip || !as) return toast("neighbour needs an IP and remote AS", true);
  BGP_NBRS.push({ ip, remote_as: as, description: $("#bgp-ndesc").value.trim() });
  ["#bgp-nip", "#bgp-nas", "#bgp-ndesc"].forEach((s) => ($(s).value = ""));
  renderBgpNbrs();
});

async function loadRouting() {
  const d = await api("/api/routing");
  renderStatics(d.static_routes || []);
  const eig = (d.eigrp || [])[0];
  $("#eigrp-badge").textContent = eig ? `AS ${eig.asn} configured` : "not configured";
  if (eig) {
    $("#eig-asn").value = eig.asn;
    $("#eig-rid").value = eig.eigrp_router_id || "";
    $("#eig-noauto").checked = eig.no_auto_summary;
    $("#eig-nets").value = eig.networks.join("\n");
    $("#eig-redist").value = eig.redistribute.join("\n");
  }
  const rip = d.rip;
  $("#rip-badge").textContent = rip ? "configured" : "not configured";
  if (rip) {
    $("#rip-ver").value = rip.version || "";
    $("#rip-noauto").checked = rip.no_auto_summary;
    $("#rip-nets").value = rip.networks.join("\n");
    $("#rip-redist").value = rip.redistribute.join("\n");
  }
  const bgp = d.bgp;
  $("#bgp-badge").textContent = bgp ? `AS ${bgp.asn} configured` : "not configured";
  if (bgp) {
    $("#bgp-asn").value = bgp.asn;
    $("#bgp-rid").value = bgp.router_id || "";
    BGP_NBRS = bgp.neighbors.map((n) => ({ ...n }));
    $("#bgp-nets").value = bgp.networks.join("\n");
    $("#bgp-redist").value = bgp.redistribute.join("\n");
  }
  renderBgpNbrs();
  loadRoutingTable().catch(() => {});
  loadPathTuning().catch(() => {});
}

async function loadOspf() {
  loadRouting().catch((e) => toast(e.message, true));
  const d = await api("/api/ospf");
  OSPF_PROCS = d.processes;
  OSPF_IFACES = d.interfaces;
  const sel = $("#ospf-proc-select");
  sel.innerHTML = OSPF_PROCS.map((p) =>
    `<option value="${p.process_id}">router ospf ${p.process_id}</option>`).join("") +
    `<option value="__new__">+ new process</option>`;
  const keep = OSPF_PROCS.find((p) => p.process_id === OSPF_SELECTED);
  const proc = keep || OSPF_PROCS[0] || null;
  sel.value = proc ? String(proc.process_id) : "__new__";
  fillOspfForm(proc);
}
$("#ospf-proc-select").addEventListener("change", (e) => {
  fillOspfForm(e.target.value === "__new__"
    ? null : OSPF_PROCS.find((p) => String(p.process_id) === e.target.value));
});

function ospfDesired() {
  const passiveDef = $("#ospf-passive-def").checked;
  const passiveBoxes = $$("#ospf-ifaces [data-ospfif]");
  const desired = {
    process_id: Number($("#ospf-pid").value),
    router_id: $("#ospf-rid").value.trim(),
    networks: OSPF_NETS.filter((n) => n.network),
    passive_default: passiveDef,
    passive_interfaces: [], no_passive_interfaces: [],
    redistribute_connected: { enabled: $("#ospf-red-conn").checked, subnets: true },
    redistribute_static: { enabled: $("#ospf-red-static").checked, subnets: true },
    default_information: { enabled: $("#ospf-definfo").checked,
                           always: $("#ospf-definfo-always").checked },
  };
  for (const b of passiveBoxes) {
    const name = b.dataset.ospfif;
    if (passiveDef && !b.checked) desired.no_passive_interfaces.push(name);
    if (!passiveDef && b.checked) desired.passive_interfaces.push(name);
  }
  return desired;
}

$("#ospf-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/ospf/preview", { body: ospfDesired() });
    const out = $("#ospf-preview-out");
    out.hidden = false;
    out.textContent =
      (r.warnings.length ? "! " + r.warnings.join("\n! ") + "\n\n" : "") +
      r.commands.join("\n");
  })
);
$("#ospf-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/ospf/apply", { body: ospfDesired() });
    await loadOspf();
    const out = $("#ospf-preview-out");
    out.hidden = false;
    out.textContent = r.commands.join("\n") + "\n\n" +
      (r.errors.length
        ? "ERRORS — the router rejected these commands:\n" +
          r.errors.map((x) => "  " + x.command + "\n    " + x.output).join("\n")
        : "✓ applied cleanly" +
          (r.warnings.length ? "\n! " + r.warnings.join("\n! ") : ""));
    toast(r.errors.length ? "applied with errors — details below" : "OSPF applied",
          !!r.errors.length);
  })
);
$("#ospf-delete").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const pid = Number($("#ospf-pid").value);
    if (!OSPF_PROCS.some((p) => p.process_id === pid))
      return toast("process " + pid + " doesn't exist on the router", true);
    if (!confirm(`Remove router ospf ${pid} entirely?`)) return;
    const r = await api("/api/ospf/apply", { body: { process_id: pid, delete: true } });
    toast(r.errors.length ? "errors removing process" : "OSPF process removed",
          !!r.errors.length);
    await loadOspf();
  })
);
$("#ospf-status-btn").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/ospf/status");
    $("#ospf-status-out").textContent =
      "── show ip ospf neighbor ──\n" + (r.neighbors || "(none)") +
      "\n\n── show ip ospf interface brief ──\n" + (r.interfaces || "(none)") +
      "\n\n── show ip route ospf ──\n" + (r.routes || "(none)");
  })
);

// ---------- devices settings ----------
let DEV_EDIT = [];
let DEV_KNOWN = [];         // the devices that existed when this page read the list
function devRow(d, i) {
  const div = document.createElement("div");
  div.className = "alloc" + (d.off ? " dev-off" : "");
  div.innerHTML = `
    <label>Name <input data-df="name" value="${esc(d.name || "")}" style="width:11em"></label>
    <label>Role <select data-df="role">
      <option ${d.role === "router" ? "selected" : ""}>router</option>
      <option ${d.role === "switch" ? "selected" : ""}>switch</option>
      <option value="tc" ${d.role === "tc" ? "selected" : ""}>tc (Total Control)</option></select></label>
    <label>Transport <select data-df="transport">
      <option ${d.transport === "serial" ? "selected" : ""}>serial</option>
      <option ${d.transport === "telnet" ? "selected" : ""}>telnet</option>
      <option ${d.transport === "ssh" ? "selected" : ""}>ssh</option></select></label>
    <label>Serial <input data-df="serial_port" value="${esc(d.serial?.port || "")}" style="width:9em"></label>
    <label>Baud <select data-df="serial_baud">
      ${[9600, 19200, 38400, 57600, 115200].map((b) =>
        `<option ${d.serial?.baud == b ? "selected" : ""}>${b}</option>`).join("")}</select></label>
    <label>Host (telnet/ssh) <input data-df="telnet_host" value="${esc(d.telnet?.host || "")}" style="width:9em"></label>
    <label>Username <input data-df="login_username" value="${esc(d.login_username || "")}" placeholder="(ssh)" style="width:6em"></label>
    <label>Enable pw <input data-df="enable_password" type="password" value="${esc(d.enable_password || "")}" style="width:7em"></label>
    <label>Login pw <input data-df="login_password" type="password" value="${esc(d.login_password || "")}" style="width:7em"></label>
    ${d.role === "tc" ? "" : `
    <label title="read-only SNMP community: with one, traffic is recorded around the clock">SNMP community <input data-df="snmp_community" type="password" value="${esc(d.snmp_community || "")}" placeholder="(none)" style="width:8em"></label>
    <label title="auto: SNMP when there's a community, else (or if SNMP doesn't answer) the command line">Polling <select data-df="poll">
      ${[["auto", "auto"], ["snmp", "SNMP only"], ["cli", "CLI only"]].map(([v, t]) =>
        `<option value="${v}" ${(d.poll || "auto") === v ? "selected" : ""}>${t}</option>`).join("")}</select></label>`}
    ${d.role === "tc" ? `
    <label>NMC address <input data-df="nmc_host" value="${esc(d.nmc?.host || "")}" placeholder="SNMP, slot 17" style="width:9em"></label>
    <label>Read community <input data-df="nmc_community" value="${esc(d.nmc?.community || "")}" placeholder="public" style="width:6em"></label>
    <label>Write community <input data-df="nmc_write_community" type="password" value="${esc(d.nmc?.write_community || "")}" placeholder="private" style="width:6em"></label>` : ""}
    ${d.off ? `<span class="tc-pill">deactivated</span>` : `<button class="small" data-devconnect="${i}">connect</button>`}
    <button class="small" data-devoff title="${d.off ? "Use this device again" : "Keep it here, but don't contact it"}">${d.off ? "activate" : "deactivate"}</button>
    <button class="del danger small">remove</button>`;
  div.querySelectorAll("[data-df]").forEach((inp) =>
    inp.addEventListener("input", () => {
      const f = inp.dataset.df;
      if (f === "serial_port") { d.serial = d.serial || {}; d.serial.port = inp.value.trim(); }
      else if (f === "serial_baud") { d.serial = d.serial || {}; d.serial.baud = Number(inp.value); }
      else if (f === "telnet_host") { d.telnet = d.telnet || { port: 23 }; d.telnet.host = inp.value.trim(); }
      else if (f.startsWith("nmc_")) { d.nmc = d.nmc || {}; d.nmc[f.slice(4)] = inp.value.trim(); }
      else d[f] = inp.value;
      if (f === "role") {
        // a Total Control is reached by telnet as adm (HiPer ARC default)
        if (inp.value === "tc") { d.transport = "telnet"; d.login_username = d.login_username || "adm"; }
        renderDevices();
      }
    }));
  div.querySelector(".del").addEventListener("click", () => {
    if (DEV_EDIT.length <= 1) return toast("keep at least one device", true);
    DEV_EDIT.splice(i, 1);
    renderDevices();
  });
  div.querySelector("[data-devoff]").addEventListener("click", (ev) =>
    busy(ev.target, async () => {
      d.off = !d.off;
      try { await saveDevices(); } catch (e) { d.off = !d.off; throw e; }
      toast(d.off ? `${d.name} is deactivated: nothing contacts it until you activate it` : `${d.name} is active again`);
      renderDevices();
      await loadDevices();
      loadMonitorStatus().catch(() => {});
    }).catch(() => {}));
  div.querySelector("[data-devconnect]")?.addEventListener("click", async (ev) =>
    busy(ev.target, async () => {
      await saveDevices();
      const r = await api("/api/connect", { body: { device: d.id, transport: d.transport } });
      toast(d.name + " connected: " + r.transport);
      await loadDevices();
    }));
  return div;
}
function renderDevices() {
  const list = $("#dev-list");
  list.innerHTML = "";
  DEV_EDIT.forEach((d, i) => list.appendChild(devRow(d, i)));
}
async function loadSettings() {
  const s = await api("/api/settings");
  DEV_EDIT = JSON.parse(JSON.stringify(s.devices));
  DEV_KNOWN = DEV_EDIT.map((d) => d.id);
  renderDevices();
  const m = s.monitoring || {};
  $("#mon-bg").checked = m.background !== false;
  $("#mon-int").value = m.interval_sec ?? 60;
  $("#mon-raw").value = m.raw_hours ?? 48;
  $("#mon-5m").value = m.min5_days ?? 30;
  $("#mon-1h").value = m.hour_days ?? 365;
  loadMonitorStatus().catch(() => {});
}

// which devices are read over SNMP, which over the command line, and why
async function loadMonitorStatus() {
  const d = await api("/api/monitoring"), c = d.collector;
  $("#mon-state").textContent = !c.background ? "— background polling is off"
    : c.last_run ? `— last background run ${fmtAgo(Date.now() / 1000 - c.last_run)} ago, took ${c.last_took} s`
    : "— background polling starts with the app";
  $("#mon-table tbody").innerHTML = d.devices.map((x) => {
    const via = x.source === "snmp" ? "SNMP" : x.source === "cli" ? "CLI" : "—";
    const note = x.error ? x.error : x.snmp_note ? x.snmp_note + " — using the command line while a dashboard is open"
      : !x.snmp ? "no SNMP community: read only while its dashboard is open" : "";
    return `<tr><td>${hdot(x.health)}</td><td>${esc(x.name)}</td><td>${via}</td>
      <td>${x.polled_at ? fmtAgo(Date.now() / 1000 - x.polled_at) + " ago" : "—"}</td>
      <td class="${x.error || x.snmp_note ? "bad" : "dim"}">${esc(note)}</td></tr>`;
  }).join("");
}
$("#mon-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const num = (id, lo, hi, dflt) => Math.min(hi, Math.max(lo, Number($(id).value) || dflt));
    await api("/api/settings", { body: { monitoring: {
      background: $("#mon-bg").checked, interval_sec: num("#mon-int", 15, 3600, 60),
      raw_hours: num("#mon-raw", 1, 720, 48), min5_days: num("#mon-5m", 1, 366, 30),
      hour_days: num("#mon-1h", 1, 3660, 365) } } });
    toast("monitoring settings saved");
  }));
async function saveDevices() {
  for (const d of DEV_EDIT)
    if (!d.id) d.id = (d.name || "device").toLowerCase().replace(/[^a-z0-9]+/g, "-")
      + "-" + Math.random().toString(36).slice(2, 6);
  await api("/api/settings", { body: { devices: DEV_EDIT, known: DEV_KNOWN } });
  DEV_KNOWN = DEV_EDIT.map((d) => d.id);
}
$("#dev-add").addEventListener("click", () => {
  DEV_EDIT.push({ id: "", name: "new device", role: "router", transport: "ssh",
    serial: { port: "/dev/ttyUSB0", baud: 9600 }, telnet: { host: "", port: 23 },
    enable_password: "", login_password: "", login_username: "" });
  renderDevices();
  // bring the new entry into view, name ready to type over
  const item = $("#dev-list").lastElementChild, name = item.querySelector("input");
  item.scrollIntoView({ behavior: "smooth", block: "center" });
  name.focus({ preventScroll: true });
  name.select();
});
$("#dev-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    await saveDevices();
    toast("devices saved");
    await loadDevices();
    await loadSettings();
  })
);

// ---------- packet capture ----------
let CAP_CURSOR = 0, CAP_TIMER = null, CAP_LINES = [];
async function loadCapture() {
  const d = await api("/api/capture/status");
  const e = d.engine;
  $("#cap-engine").innerHTML = e.ok
    ? `<span style="color:var(--green)">tcpdump ready</span>`
    : `<span style="color:var(--red)">unavailable</span> — ${e.reason || "?"}`;
  $("#cap-iface").innerHTML = d.interfaces.map((i) =>
    `<option value="${i.name}">${i.name} — ${i.state}${i.virtual ? " (virtual)" : ""}</option>`).join("");
  $("#cap-start").disabled = !e.ok;
  // remote-capture row: switches we can drive, and where GRE arrives here
  $("#cape-dev").innerHTML = DEVICES.filter((x) => x.role === "switch")
    .map((x) => `<option value="${x.id}">${x.name}</option>`).join("")
    || `<option value="">no switch configured</option>`;
  $("#cape-iface").innerHTML = d.interfaces.map((i) =>
    `<option value="${i.name}" ${i.state === "up" && !i.virtual ? "selected" : ""}>${i.name} — ${i.state}</option>`).join("");
  $("#cape-start").disabled = !e.ok;
  reflectCapture(d);
  if (d.running && !CAP_TIMER) startCapPoll();
}
function capeBody(preview) {
  return {
    device: $("#cape-dev").value,
    source: $("#cape-src").value.trim(),
    direction: $("#cape-dir").value,
    iface: $("#cape-iface").value,
    seconds: Number($("#cape-secs").value) || 300,
    preview: !!preview,
  };
}
$("#cape-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/capture/remote", { body: capeBody(true) });
    $("#cape-out").hidden = false;
    $("#cape-out").textContent = r.ok
      ? `switch ${$("#cape-dev").value} → this PC at ${r.dest_ip}\n(sourced from ${r.origin_ip})\n\n` + r.commands.join("\n")
      : "ERROR: " + r.error;
  })
);
$("#cape-start").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if (!$("#cape-src").value.trim()) return toast("what should I watch?", true);
    CAP_LINES = []; CAP_CURSOR = 0; $("#cap-out").textContent = "";
    const r = await api("/api/capture/remote", { body: capeBody(false) });
    $("#cape-out").hidden = false;
    if (!r.ok) {
      $("#cape-out").textContent = "ERROR: " + r.error +
        (r.errors ? "\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n") : "");
      return toast("remote capture failed", true);
    }
    $("#cape-out").textContent =
      (r.warning ? "⚠ " + r.warning + "\n\n" : "") +
      `mirroring ${$("#cape-src").value} → ${r.dest_ip} (erspan)\n` +
      r.commands.join("\n") +
      `\n\nthe switch session is removed automatically when the capture stops`;
    toast(r.warning ? "started — but see the warning" : "remote capture running",
          !!r.warning);
    startCapPoll();
  })
);
function reflectCapture(d) {
  const running = d.running;
  $("#cap-stop").disabled = !running;
  $("#cap-start").disabled = running || !($("#cap-engine").textContent.includes("ready"));
  const m = d.meta || {};
  $("#cap-status").textContent = running
    ? `capturing on ${m.iface}${m.filter ? " [" + m.filter + "]" : ""} — ${m.mode} mode`
    + (d.pcap_size != null ? ` — ${(d.pcap_size / 1024).toFixed(1)} KB` : "")
    : (m.iface ? "stopped." : "");
  $("#cap-dl").hidden = !(m.mode === "pcap" && d.pcap_size);
}
function appendCapLines(lines) {
  if (!lines.length) return;
  CAP_LINES.push(...lines.map((x) => x.t));
  if (CAP_LINES.length > 4000) CAP_LINES = CAP_LINES.slice(-4000);
  const out = $("#cap-out");
  const atBottom = out.scrollTop + out.clientHeight >= out.scrollHeight - 30;
  out.textContent = CAP_LINES.join("\n");
  if (atBottom) out.scrollTop = out.scrollHeight;
}
function startCapPoll() {
  clearInterval(CAP_TIMER);
  CAP_TIMER = setInterval(async () => {
    if (!$("#tab-capture").classList.contains("active")) return;
    const d = await api("/api/capture/packets?cursor=" + CAP_CURSOR);
    CAP_CURSOR = d.cursor;
    appendCapLines(d.lines);
    reflectCapture(d);
    if (!d.running) { clearInterval(CAP_TIMER); CAP_TIMER = null; }
  }, 1000);
}
$("#cap-start").addEventListener("click", (e) =>
  busy(e.target, async () => {
    CAP_LINES = []; CAP_CURSOR = 0; $("#cap-out").textContent = "";
    const r = await api("/api/capture/start", { body: {
      iface: $("#cap-iface").value,
      filter: $("#cap-filter").value.trim(),
      mode: $("#cap-mode").value,
      seconds: Number($("#cap-secs").value) || 0,
    }});
    if (!r.ok) return toast("capture: " + r.error, true);
    toast("capture started");
    startCapPoll();
    loadCapture().catch(() => {});
  })
);
$("#cap-stop").addEventListener("click", (e) =>
  busy(e.target, async () => {
    await api("/api/capture/stop", { body: {} });
    clearInterval(CAP_TIMER); CAP_TIMER = null;
    loadCapture().catch(() => {});
  })
);

// ---------- UniFi controller ----------
async function loadUnifi() {
  try {
    const cfg = await api("/api/unifi/config");
    $("#uf-url").value = cfg.url || "";
    $("#uf-user").value = cfg.username || "";
    $("#uf-site").value = cfg.site || "";
    $("#uf-pass").placeholder = cfg.password_set ? "(kept if blank)" : "";
    if (!cfg.url) return;
    const d = await api("/api/unifi/overview");
    if (!d.configured) return;
    if (d.error) { $("#uf-overview").textContent = "UniFi: " + d.error; return; }
    $("#uf-overview").innerHTML = `
      <table><thead><tr><th>Device</th><th>Model</th><th>IP</th><th>State</th><th>Version</th><th>PoE in use</th></tr></thead>
      <tbody>${d.devices.map((x) => `<tr>
        <td>${x.name}</td><td>${x.model || ""}</td><td>${x.ip || ""}</td>
        <td>${x.state === 1 ? "online" : `<span style="color:var(--red)">offline</span>`}</td>
        <td>${x.version || ""}</td>
        <td>${x.ports.filter((p) => p.poe_power > 0).length || ""}</td>
      </tr>`).join("")}</tbody></table>
      <p class="hint">${d.clients.length} clients known to the controller
        (${d.clients.filter((c) => c.wired).length} wired).</p>`;
  } catch (e) {
    $("#uf-overview").textContent = "UniFi: " + e.message;
  }
}
$("#uf-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/unifi/config", { body: {
      url: $("#uf-url").value.trim(),
      username: $("#uf-user").value.trim(),
      password: $("#uf-pass").value,
      site: $("#uf-site").value.trim() || "default",
    }});
    toast(r.ok ? `UniFi connected — ${r.devices} device(s) found` :
                 "UniFi: " + (r.error || "login failed"), !r.ok);
    if (r.ok) await loadUnifi();
  })
);

// ---------- UniFi tab: device cards + clickable port grids ----------
let UF = null, UPE = null;   // overview cache; port being edited
async function loadUnifiTab() {
  const box = $("#unifi-devs");
  box.innerHTML = `<p class="hint">talking to the controller…</p>`;
  const d = await api("/api/unifi/overview");
  if (!d.configured) {
    box.innerHTML = `<p class="hint">Not configured — set the controller URL and a local
      admin account on the Devices tab.</p>`;
    return;
  }
  if (d.error) { box.innerHTML = `<p class="hint">UniFi: ${d.error}</p>`; return; }
  UF = d;
  const who = {};   // (sw_mac|port) -> client name
  d.clients.forEach((c) => {
    if (c.wired && c.sw_mac && c.sw_port)
      who[c.sw_mac + "|" + c.sw_port] = c.name;
  });
  box.innerHTML = d.devices.map((dev) => {
    const head = `<h2 style="margin-top:14px">${dev.name}
      <span class="hint" style="margin-left:8px">${dev.model || ""} · ${dev.ip || "?"} ·
        ${dev.state === 1 ? "online" : '<span style="color:var(--red)">OFFLINE</span>'} ·
        v${dev.version || "?"}</span>
      <span class="right">
        <button class="small" data-uflocate="${dev.mac}" title="blink this device's LED">Locate</button>
        <button class="small" data-ufrestart="${dev.mac}" data-ufname="${dev.name}">Restart</button>
      </span></h2>`;
    if (!dev.ports.length) return head;   // APs: card only
    const tiles = dev.ports.map((p) => {
      const client = who[dev.mac + "|" + p.idx];
      const cls = !p.enable ? "shut" : p.up ? "up" : "down";
      const watts = p.poe_power > 0 ? Number(p.poe_power).toFixed(1) + "W" : "";
      return `<div class="port ${cls}" data-uf="${dev.mac}|${p.idx}"
        title="port ${p.idx}${p.name ? " — " + p.name : ""}${client ? " — " + client : ""} — ${!p.enable ? "DISABLED" : p.up ? (p.speed >= 1000 ? p.speed / 1000 + "G" : p.speed + "M") : "no link"}${watts ? " — " + watts : ""}">
        <div class="pn">${p.idx}</div>
        <div class="pv">${client || p.name || (p.media === "SFP" ? "SFP" : "")}</div>
        <div class="pd">${!p.enable ? "DISABLED" : p.up ? ((p.speed >= 1000 ? p.speed / 1000 + "G" : p.speed + "M") + (watts ? " ⚡" + watts : "")) : "—"}</div>
      </div>`;
    }).join("");
    return head + `<div class="port-grid">${tiles}</div>`;
  }).join("");
  $$("#unifi-devs [data-uf]").forEach((el) =>
    el.addEventListener("click", () => openUnifiPort(el.dataset.uf)));
  $$("#unifi-devs [data-uflocate]").forEach((b) =>
    b.addEventListener("click", () => busy(b, async () => {
      const on = b.dataset.on !== "1";
      const r = await api("/api/unifi/cmd",
        { body: { action: on ? "locate" : "unlocate", mac: b.dataset.uflocate } });
      if (!r.ok) return toast("UniFi: " + r.error, true);
      b.dataset.on = on ? "1" : "";
      b.textContent = on ? "Locating…" : "Locate";
      toast(on ? "LED blinking — press again to stop" : "locate off");
    })));
  $$("#unifi-devs [data-ufrestart]").forEach((b) =>
    b.addEventListener("click", () => busy(b, async () => {
      if (!confirm(`Restart ${b.dataset.ufname}? It drops off the network for a couple of minutes.`)) return;
      const r = await api("/api/unifi/cmd",
        { body: { action: "restart", mac: b.dataset.ufrestart } });
      toast(r.ok ? `${b.dataset.ufname} restarting` : "UniFi: " + r.error, !r.ok);
    })));
}

async function loadUnifiClientsTab() {
  const d = await api("/api/unifi/overview");
  if (d.configured && !d.error) UF = d;
  renderUnifiClients();
}

let UFC_SORT = { key: "name", dir: 1 };
function ipKey(ip) {
  const m = /^(\d+)\.(\d+)\.(\d+)\.(\d+)$/.exec(ip || "");
  return m ? m.slice(1).reduce((a, x) => a * 256 + Number(x), 0) : Infinity;
}
function renderUnifiClients() {
  if (!UF) return;
  const f = ($("#ufc-filter").value || "").toLowerCase();
  const devname = {};
  UF.devices.forEach((d) => (devname[d.mac] = d.name));
  const where = (c) => c.wired
    ? (devname[c.sw_mac] || "") + (c.sw_port ? " p" + c.sw_port : "")
    : (c.essid || "wifi");
  const keyed = {
    name: (c) => (c.name || "￿").toLowerCase(),   // unnamed sink to bottom
    ip: (c) => ipKey(c.ip),
    mac: (c) => (c.oui || "￿") + c.mac,           // manufacturer groups together
    network: (c) => (c.network || "￿").toLowerCase(),
    where: (c) => where(c).toLowerCase() || "￿",
  }[UFC_SORT.key] || ((c) => c.name || "");
  const rows = UF.clients
    .filter((c) => !f || JSON.stringify(c).toLowerCase().includes(f))
    .sort((a, b) => {
      const x = keyed(a), y = keyed(b);
      return (x < y ? -1 : x > y ? 1 : 0) * UFC_SORT.dir;
    })
    .slice(0, 200)
    .map((c) => `<tr${c.blocked ? ' style="color:var(--red)"' : ""}>
      <td>${c.name || ""}${c.blocked ? " (BLOCKED)" : ""}</td>
      <td>${c.ip || ""}</td>
      <td class="mono">${c.mac}${c.oui ? ` <span class="hint" style="margin:0">(${c.oui.slice(0, 24)})</span>` : ""}</td>
      <td>${c.network || ""}</td>
      <td>${where(c)}</td>
      <td><button class="small ${c.blocked ? "accent" : "danger"}"
        data-ufblock="${c.mac}" data-ufbname="${(c.name || c.mac)}"
        data-blocked="${c.blocked ? 1 : ""}">${c.blocked ? "unblock" : "block"}</button></td>
    </tr>`).join("");
  $$("#ufc-table th[data-sort]").forEach((th) => {
    th.textContent = th.textContent.replace(/ [▲▼]$/, "");
    if (th.dataset.sort === UFC_SORT.key)
      th.textContent += UFC_SORT.dir > 0 ? " ▲" : " ▼";
  });
  $("#ufc-table tbody").innerHTML = rows || `<tr><td colspan="6">no clients</td></tr>`;
  $$("#ufc-table [data-ufblock]").forEach((b) =>
    b.addEventListener("click", () => busy(b, async () => {
      const blocking = !b.dataset.blocked;
      if (blocking && !confirm(`BLOCK ${b.dataset.ufbname}? It loses all network access until unblocked.`)) return;
      const r = await api("/api/unifi/cmd",
        { body: { action: blocking ? "block" : "unblock", mac: b.dataset.ufblock } });
      toast(r.ok ? `${b.dataset.ufbname} ${blocking ? "blocked" : "unblocked"}` : "UniFi: " + r.error, !r.ok);
      if (r.ok) setTimeout(() => loadUnifiTab().catch(() => {}), 2000);
    })));
}
$("#ufc-filter").addEventListener("input", renderUnifiClients);
$$("#ufc-table th[data-sort]").forEach((th) =>
  th.addEventListener("click", () => {
    UFC_SORT = { key: th.dataset.sort,
                 dir: UFC_SORT.key === th.dataset.sort ? -UFC_SORT.dir : 1 };
    renderUnifiClients();
  }));

async function loadUnifiNets() {
  const d = await api("/api/unifi/networks");
  if (!d.configured || d.error) return;
  $("#ufn-table tbody").innerHTML = d.networks.map((n) => `<tr>
    <td>${n.name}</td><td>${n.vlan ?? ""}</td><td class="mono">${n.subnet || ""}</td>
    <td>${n.dhcp ? n.dhcp_range || "on" : ""}</td><td>${n.purpose || ""}</td>
  </tr>`).join("") || `<tr><td colspan="5">none</td></tr>`;
  $("#ufw-table tbody").innerHTML = d.wlans.map((w) => `<tr>
    <td>${w.ssid}</td>
    <td>${w.enabled ? "on" : '<span style="color:var(--red)">off</span>'}</td>
    <td>${w.security || ""}</td><td>${w.network || ""}</td>
    <td>${[w.guest ? "guest" : "", w.hidden ? "hidden" : ""].filter(Boolean).join(" ")}</td>
  </tr>`).join("") || `<tr><td colspan="5">none</td></tr>`;
  let fw = d.firewall_rules.map((r) => `<tr>
    <td>${r.ruleset || ""}</td><td>${r.index ?? ""}</td>
    <td>${r.name || ""}${r.enabled ? "" : " (disabled)"}</td>
    <td>${r.action || ""}</td><td>${r.src}</td><td>${r.dst}</td>
    <td>${r.proto}${r.dst_port ? ":" + r.dst_port : ""}</td>
  </tr>`).join("");
  // new UniFi OS uses the zone-based firewall instead of classic rules
  if (!fw && (d.firewall_policies || []).length)
    fw = d.firewall_policies.map((p) => `<tr${p.enabled ? "" : ' style="opacity:.5"'}>
      <td>${p.src} &rarr; ${p.dst}</td><td>${p.index ?? ""}</td>
      <td>${p.name || ""}${p.predefined ? " *" : ""}</td>
      <td>${p.action || ""}</td><td>${p.src}</td><td>${p.dst}</td><td></td>
    </tr>`).join("") +
      `<tr><td colspan="7" class="hint">* predefined by UniFi — zone-based firewall, read via the v2 API</td></tr>`;
  $("#uff-table tbody").innerHTML = fw || `<tr><td colspan="7">no firewall rules</td></tr>`;
  $("#ufp-table tbody").innerHTML = d.port_forwards.map((p) => `<tr>
    <td>${p.name || ""}</td><td>${p.proto || ""}</td><td>${p.dst_port || ""}</td>
    <td class="mono">${p.fwd}</td>
    <td>${p.enabled ? "on" : '<span style="color:var(--red)">off</span>'}</td>
  </tr>`).join("") || `<tr><td colspan="5">no port forwards</td></tr>`;
  $("#uft-rules").textContent = d.traffic_rules.length
    ? `Plus ${d.traffic_rules.length} v2 traffic rule(s): ` +
      d.traffic_rules.map((t) => `${t.name} (${t.action}${t.enabled ? "" : ", disabled"})`).join("; ")
    : "";
}

function openUnifiPort(key) {
  const [mac, idx] = key.split("|");
  const dev = UF.devices.find((d) => d.mac === mac);
  const p = dev.ports.find((x) => String(x.idx) === idx);
  UPE = { mac, idx: Number(idx), dev: dev.name, poe: !!p.poe_capable,
          was_fwd: p.forward || "all" };
  $("#unifi-port-edit").hidden = false;
  $("#upe-title").textContent = `${dev.name} — port ${idx}`;
  $("#upe-name").value = p.name || "";
  $("#upe-fwd").value = ["all", "native", "disabled"].includes(p.forward)
    ? p.forward : "all";
  $("#upe-net").innerHTML =
    `<option value="">(default)</option>` +
    (UF.networks || []).map((n) =>
      `<option value="${n.id}" ${n.id === p.native_id ? "selected" : ""}>${n.name}</option>`).join("");
  $("#upe-poe").value = p.poe_capable ? (p.poe_mode || "auto") : "";
  $("#upe-poe").disabled = !p.poe_capable;
  $("#upe-cycle").disabled = !p.poe_capable || !(p.poe_power > 0);
  $("#upe-speed").value = p.autoneg ? "auto" : String(p.speed || "auto");
  $("#upe-dup").value = p.full_duplex === false ? "half" : "full";
  $("#upe-dup").disabled = p.autoneg;
  $("#upe-iso").checked = !!p.isolation;
  // mirror dropdown: this port can echo any OTHER port on the same device
  $("#upe-mirror").innerHTML = `<option value="0">— off —</option>` +
    dev.ports.filter((x) => x.idx !== p.idx)
      .map((x) => `<option value="${x.idx}" ${x.idx === p.mirror_from ? "selected" : ""}>port ${x.idx}${x.name && x.name !== "Port " + x.idx ? " (" + x.name + ")" : ""}</option>`).join("");
  $("#upe-mirror").value = p.mirror_from || "0";
  // what's plugged in: another UniFi device (by its uplink), or a client
  const child = UF.devices.find((d) =>
    d.uplink_mac === mac && String(d.uplink_port) === idx);
  const cl = UF.clients.find((c) =>
    c.wired && c.sw_mac === mac && String(c.sw_port) === idx);
  $("#upe-conn").textContent = child
    ? `Connected: ${child.name} — UniFi ${child.model || ""}, ${child.ip || "?"} (${child.mac})`
    : cl
    ? `Connected: ${cl.name || "unnamed"} — ${cl.ip || "no ip"} (${cl.mac}${cl.oui ? ", " + cl.oui : ""})`
    : p.up
    ? `Link up at ${p.speed >= 1000 ? p.speed / 1000 + "G" : p.speed + "M"} — no client identified`
    : "Nothing connected";
  $("#unifi-port-edit").scrollIntoView({ behavior: "smooth", block: "start" });
}
$("#upe-speed").addEventListener("change", () =>
  ($("#upe-dup").disabled = $("#upe-speed").value === "auto"));
$("#upe-cancel").addEventListener("click", () => ($("#unifi-port-edit").hidden = true));
$("#upe-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if (!UPE) return;
    const fwd = $("#upe-fwd").value;
    if (fwd === "disabled" && UPE.was_fwd !== "disabled" &&
        !confirm(`DISABLE ${UPE.dev} port ${UPE.idx}? If it's an uplink you'll cut off everything behind it.`)) return;
    if (fwd !== UPE.was_fwd && fwd !== "disabled" && UPE.was_fwd === "all" &&
        !confirm(`Change ${UPE.dev} port ${UPE.idx} from trunk to access? Tagged traffic on it stops flowing.`)) return;
    const set = {
      name: $("#upe-name").value.trim(),
      forward: fwd,
      isolation: $("#upe-iso").checked,
    };
    const net = $("#upe-net").value;
    if (net) set.native_id = net;
    set.mirror_from = Number($("#upe-mirror").value) || 0;
    if (!$("#upe-poe").disabled && $("#upe-poe").value) set.poe_mode = $("#upe-poe").value;
    const sp = $("#upe-speed").value;
    if (sp === "auto") set.autoneg = true;
    else {
      set.autoneg = false;
      set.speed = Number(sp);
      set.full_duplex = $("#upe-dup").value !== "half";
    }
    const r = await api("/api/unifi/port", { body: { mac: UPE.mac, port_idx: UPE.idx, set } });
    toast(r.ok ? `port ${UPE.idx} updated — device is reprovisioning` : "UniFi: " + r.error, !r.ok);
    if (r.ok) { $("#unifi-port-edit").hidden = true; setTimeout(() => loadUnifiTab().catch(() => {}), 5000); }
  })
);
$("#upe-cycle").addEventListener("click", (e) =>
  busy(e.target, async () => {
    if (!UPE) return;
    if (!confirm(`Power-cycle PoE on ${UPE.dev} port ${UPE.idx}?`)) return;
    const r = await api("/api/unifi/cycle", { body: { mac: UPE.mac, port_idx: UPE.idx } });
    toast(r.ok ? `port ${UPE.idx} power-cycled` : "UniFi: " + r.error, !r.ok);
  })
);
$("#unifi-refresh").addEventListener("click", (e) => busy(e.target, loadUnifiTab));

// ---------- DNS server ----------
function dnsBody() {
  const lines = (s) => $(s).value.split("\n").map((x) => x.trim()).filter(Boolean);
  return {
    enabled: $("#dns-enabled").checked,
    lookup: $("#dns-lookup").checked,
    domain: $("#dns-domain").value.trim(),
    source_interface: $("#dns-srcif").value,
    name_servers: lines("#dns-fwd"),
    primary_zones: lines("#dns-zones").map((l) => {
      const [zone, ns, mailbox] = l.split(/\s+/);
      return { zone, ns, mailbox };
    }),
  };
}
async function loadDns() {
  const d = await api("/api/dns");
  const s = d.dns || {};
  $("#dns-badge").innerHTML = s.server
    ? `<span style="color:var(--green)">answering queries</span>`
    : `<span style="color:var(--red)">server off</span>`;
  $("#dns-enabled").checked = !!s.server;
  $("#dns-lookup").checked = s.lookup !== false;
  $("#dns-domain").value = s.domain || "";
  $("#dns-fwd").value = (s.name_servers || []).join("\n");
  $("#dns-zones").value = (s.primary_zones || [])
    .map((z) => `${z.zone} ${z.ns} ${z.mailbox}`).join("\n");
  $("#dns-srcif").innerHTML = `<option value="">(default)</option>` +
    (d.interfaces || []).map((i) =>
      `<option ${i === s.source_interface ? "selected" : ""}>${i}</option>`).join("");
  $("#dns-addrs").innerHTML = "Clients can point at: " +
    ((d.addresses || []).map((a) =>
      `<span class="mono">${a.ip}</span> (${a.interface})`).join(", ") || "no addresses");
  const hosts = s.hosts || [];
  $("#dns-hostcount").textContent = hosts.length + " record(s)";
  $("#dns-host-table tbody").innerHTML = hosts.map((h) => `<tr>
    <td class="mono">${h.name}</td><td class="mono">${(h.ips || []).join(", ")}</td>
    <td><button class="small danger" data-dhdel="${h.name}">del</button></td>
  </tr>`).join("") || `<tr><td colspan="3">no host records yet</td></tr>`;
  $$("#dns-host-table [data-dhdel]").forEach((b) =>
    b.addEventListener("click", () => busy(b, async () => {
      const r = await api("/api/dns/hosts",
        { body: { hosts: [{ name: b.dataset.dhdel, delete: true }] } });
      toast(r.errors?.length ? "delete failed" : "record removed", !!r.errors?.length);
      await loadDns();
    })));
}
$("#dns-preview").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/dns/apply", { body: { ...dnsBody(), preview: true } });
    $("#dns-out").hidden = false;
    $("#dns-out").textContent = (r.warnings?.length ? "! " + r.warnings.join("\n! ") + "\n\n" : "")
      + (r.commands.join("\n") || "(no changes)");
  })
);
$("#dns-apply").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/dns/apply", { body: dnsBody() });
    $("#dns-out").hidden = false;
    $("#dns-out").textContent = r.commands.join("\n") + "\n\n" +
      (r.errors?.length ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
                        : "✓ applied" + (r.warnings?.length ? "\n! " + r.warnings.join("\n! ") : ""));
    toast(r.errors?.length ? "applied with errors" : "DNS settings applied", !!r.errors?.length);
    await loadDns();
  })
);
$("#dh-add").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const name = $("#dh-name").value.trim(), ip = $("#dh-ip").value.trim();
    if (!name || !ip) return toast("name and address, please", true);
    const r = await api("/api/dns/hosts", { body: { text: `${name} ${ip}` } });
    if (r.errors?.length) return toast("add failed — see output", true);
    $("#dh-name").value = $("#dh-ip").value = "";
    toast("record added");
    await loadDns();
  })
);
function dhBulk(preview) {
  return async (e) => busy(e.target, async () => {
    const r = await api("/api/dns/hosts", { body: {
      text: $("#dh-bulk").value, replace: $("#dh-replace").checked, preview } });
    $("#dh-out").hidden = false;
    $("#dh-out").textContent = (r.warnings?.length ? "! " + r.warnings.join("\n! ") + "\n\n" : "")
      + (r.commands.join("\n") || "(no changes)")
      + (preview ? "" : (r.errors?.length
          ? "\n\nERRORS:\n" + r.errors.map((x) => x.output).join("\n") : "\n\n✓ applied"));
    if (!preview) { toast(r.errors?.length ? "import had errors" : "records imported", !!r.errors?.length); await loadDns(); }
  });
}
$("#dh-bulk-preview").addEventListener("click", dhBulk(true));
$("#dh-bulk-apply").addEventListener("click", dhBulk(false));
$("#dns-test-go").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/dns/lookup", { body: { name: $("#dns-test-name").value.trim() } });
    $("#dns-test-out").hidden = false;
    $("#dns-test-out").textContent = (r.ping || "") + "\n" + (r.hosts || "");
  })
);


// ---------- USR / 3Com Total Control ----------
let TC_MODEMS = [], TC_SEL = null, TC_BUSY = false, TC_READING = false, TC_LAST = 0;
const kbps = (b) => b ? (b >= 1000 ? (b / 1000).toFixed(b % 1000 ? 1 : 0) + "k" : b) : "";

async function loadTcChassis() {
  const d = await api("/api/tc/chassis");
  const n = d.nmc, arc = d.arc;
  const sys = arc?.system || {};
  $("#tc-sys").textContent = [sys["System Version"] && "ARC " + sys["System Version"],
    n?.nmc?.software && "NMC " + n.nmc.software,
    sys["System UpTime"] && "up " + sys["System UpTime"]].filter(Boolean).join(" · ");
  const pill = (label, st) => {
    const good = /^(good|ok|operational)$/i.test(st || "");
    const warn = /warn|nonCritical/i.test(st || "");
    return `<span class="tc-pill ${good ? "good" : warn ? "warn" : st === "empty" ? "" : "bad"}">${esc(label)}: ${esc(st || "?")}</span>`;
  };
  $("#tc-health").innerHTML = n ? [
      pill("NMC", n.nmc.status) + (n.nmc.temperature != null ? `<span class="tc-pill">${esc(n.nmc.temperature)}&deg;C</span>` : ""),
      ...n.power.map((p) => pill("PSU " + p.descr, p.status)),
      ...n.environment.map((e) => pill(e.sensor, e.status)),
    ].join("") : "";
  // slot map: NMC inventory first (authoritative), else the ARC's view
  let slots = [];
  if (n) slots = n.slots.filter((s) => s.slot <= 17).map((s) => ({
      slot: s.slot, card: s.card, sub: [s.sw_version && "v" + s.sw_version, s.oper].filter(Boolean).join(" · "),
      bad: s.oper && s.oper !== "operational" }));
  else if (arc) slots = arc.chassis.filter((c) => !c.empty).map((c) => ({
      slot: c.slot, card: c.description, sub: `${c.ports} ports · ${c.type.toLowerCase()}` }));
  const by = Object.fromEntries(slots.map((s) => [s.slot, s]));
  $("#tc-slots").innerHTML = Array.from({ length: 17 }, (_, i) => i + 1).map((k) => {
    const s = by[k];
    return `<div class="tc-slot ${s ? (s.bad ? "bad" : "full") : ""}" title="slot ${k}">
      <div class="n mono">${k}</div>
      <div class="c">${s ? esc(s.card) : "<span class='hint'>empty</span>"}</div>
      <div class="hint">${s ? esc(s.sub) : ""}</div></div>`;
  }).join("");
  const errs = [d.nmc_error && "NMC: " + d.nmc_error, d.arc_error && "HiPer ARC: " + d.arc_error].filter(Boolean);
  $("#tc-chassis-err").hidden = !errs.length;
  $("#tc-chassis-err").textContent = errs.join("  ·  ");
}

function tcModemTile(m, i) {
  const idle = m.state === "idle";           // the NMC keeps the last call's numbers
  const who = idle ? "" : m.user || m.calling || "";
  const speed = m.rx_bps ? `${kbps(m.rx_bps)}/${kbps(m.tx_bps)}` : "";
  const title = [`slot ${m.slot} modem ${m.channel}: ${m.status}`,
    m.user && "user " + m.user, m.calling && (idle ? "last call from " : "from ") + m.calling,
    m.dialed && "dialed " + m.dialed, speed && speed + " bps",
    m.modulation, m.duration, m.last_disconnect && "last drop: " + m.last_disconnect]
    .filter(Boolean).join("\n");
  return `<div class="tc-mdm ${m.state}" data-tcm="${i}" title="${esc(title)}">
    <div class="ch mono">${m.channel}</div>
    <div class="who">${esc(who)}</div>
    <div class="sp mono">${m.state === "online" ? esc(speed) : esc(m.state === "idle" ? "" : m.status)}</div>
  </div>`;
}

async function loadTcModems() {
  if (TC_BUSY) return;
  TC_BUSY = true;
  TC_LAST = Date.now();
  let d;
  try { d = await api("/api/tc/modems"); } finally { TC_BUSY = false; }
  TC_MODEMS = d.modems || [];
  const online = TC_MODEMS.filter((m) => m.state === "online").length;
  TC_READING = TC_MODEMS.length < d.total || (!TC_MODEMS.length && !d.nmc_error);
  $("#tc-mdm-sum").textContent = TC_READING ? `reading the modems… ${TC_MODEMS.length}${d.total ? " of " + d.total : ""}`
    : TC_MODEMS.length ? `${online} online / ${TC_MODEMS.length} modems` : "";
  const slots = [...new Set(TC_MODEMS.map((m) => m.slot))];
  $("#tc-modems").innerHTML = slots.map((s) => `
    <div class="tc-mdm-row"><div class="lab hint">slot ${s}</div>
      <div class="tc-mdm-grid">${TC_MODEMS.map((m, i) => m.slot === s ? tcModemTile(m, i) : "").join("")}</div>
    </div>`).join("") || `<p class="hint">no modem data${d.nmc_error ? "" : " yet"}</p>`;
  $$("#tc-modems [data-tcm]").forEach((el) =>
    el.addEventListener("click", () => tcSelectModem(TC_MODEMS[Number(el.dataset.tcm)])));
  const errs = [d.nmc_error && "NMC: " + d.nmc_error, d.arc_error && "HiPer ARC: " + d.arc_error].filter(Boolean);
  $("#tc-mdm-err").hidden = !errs.length;
  $("#tc-mdm-err").textContent = errs.join("  ·  ");
  renderTcSpans(d.spans || []);
  renderTcConnections(d.connections || [], TC_MODEMS);
}

function tcSelectModem(m) {
  TC_SEL = m;
  $("#tc-mdm-edit").hidden = false;
  $("#tc-mdm-name").textContent = `slot:${m.slot}/mod:${m.channel}`;
  $("#tc-mdm-info").textContent = m.state === "online"
    ? `${m.user || m.calling || "caller"} · ${kbps(m.rx_bps)}/${kbps(m.tx_bps)} ${m.modulation || ""} · ${m.duration || ""}`
    : m.status;
}
$("#tc-mdm-close").addEventListener("click", () => { $("#tc-mdm-edit").hidden = true; });
$("#tc-mdm-hangup").addEventListener("click", (e) => busy(e.target, async () => {
  const m = TC_SEL;
  if (!confirm(`Hang up the call on slot ${m.slot} modem ${m.channel}?`)) return;
  const r = await api("/api/tc/modem", { body: { action: "hangup", slot: m.slot, channel: m.channel } });
  toast(r.ok ? "call dropped" : "hang up failed: " + (r.errors?.[0]?.output || ""), !r.ok);
  await loadTcModems();
}));
$("#tc-mdm-reset").addEventListener("click", (e) => busy(e.target, async () => {
  const m = TC_SEL;
  if (!confirm(`Software-reset DSP channel slot ${m.slot} modem ${m.channel}?\n\n` +
               `Drops any call on it. Only this one channel is reset.`)) return;
  await api("/api/tc/modem", { body: { action: "reset", slot: m.slot, channel: m.channel } });
  toast("modem reset");
  setTimeout(() => loadTcModems().catch(() => {}), 3000);
}));

function renderTcSpans(spans) {
  $("#tc-span-panel").hidden = !spans.length;
  $("#tc-spans").innerHTML = spans.map((sp) => `
    <div class="tc-mdm-row"><div class="lab hint">slot ${sp.slot} span</div>
      <div class="slot-grid">${sp.timeslots.map((t) => {
        const cls = t.dchan ? "pri dchan" : t.busy ? "busyb" : t.out ? "tc-out" : "b";
        return `<div class="slot ${cls}" data-span="${sp.span_entity}" data-ts="${t.ts}"
          title="ts ${t.ts}: ${esc(t.status)}${t.modem_channel ? " → modem " + t.modem_channel : ""}">${t.ts}
          <small>${t.dchan ? "D" : t.busy ? "●" : t.out ? "×" : "B"}</small></div>`;
      }).join("")}</div></div>`).join("");
  $$("#tc-spans [data-ts]").forEach((el) => el.addEventListener("click", () => {
    if (el.classList.contains("dchan")) return;
    const choice = prompt(`Timeslot ${el.dataset.ts}: type soft, hard, or in\n\n` +
      `soft = busy out after the call ends\nhard = busy out now (drops the call)\nin = return to service`);
    const action = { soft: "soft_busy", hard: "hard_busy", in: "in_service" }[(choice || "").trim().toLowerCase()];
    if (!action) return;
    busy(el, async () => {
      const r = await api("/api/tc/timeslot", { body: { span_entity: Number(el.dataset.span), ts: Number(el.dataset.ts), action } });
      toast(`timeslot ${el.dataset.ts}: ${r.note || action.replace("_", " ")}`, !!r.note);
      setTimeout(() => loadTcModems().catch(() => {}), 2000);
    });
  }));
}

function renderTcConnections(conns, modems) {
  const mdm = Object.fromEntries(modems.map((m) => [`${m.slot}/${m.channel}`, m]));
  $("#tcu-conn tbody").innerHTML = conns.map((c) => {
    const m = mdm[`${c.slot}/${c.mod}`];
    return `<tr><td class="mono">${esc(c.ifname)}</td><td>${esc(c.user || "—")}</td>
      <td>${esc(c.type || "")}</td><td>${c.dll === "INVALID" ? "not signed in yet" : esc(c.dll || "")}</td><td>${esc(c.start)}</td>
      <td class="mono">${m?.rx_bps ? `${kbps(m.rx_bps)}/${kbps(m.tx_bps)} ${esc(m.modulation || "")}` : ""}</td>
      <td>${c.user ? `<button class="small danger" data-tcdisc="${esc(c.user)}">disconnect</button>` : ""}</td></tr>`;
  }).join("") || `<tr><td colspan="7" class="hint">nobody dialed in</td></tr>`;
  $$("#tcu-conn [data-tcdisc]").forEach((b) => b.addEventListener("click", () => busy(b, async () => {
    if (!confirm(`Disconnect ${b.dataset.tcdisc}?`)) return;
    const r = await api("/api/tc/users", { body: { action: "disconnect", name: b.dataset.tcdisc } });
    toast(r.ok ? "disconnected" : "failed: " + (r.errors?.[0]?.output || ""), !r.ok);
    await loadTcUsers();
  })));
}

async function loadTc() {
  await Promise.all([loadTcChassis().catch((e) => toast(e.message, true)),
                     loadTcModems().catch((e) => toast(e.message, true))]);
}
$("#tc-refresh").addEventListener("click", (e) => busy(e.target, loadTc));
setInterval(() => {
  if (!document.hidden && deviceRole() === "tc" && $("#tc-auto").checked
      && $("#tab-tc").classList.contains("active")
      && Date.now() - TC_LAST > (TC_READING ? 1500 : 4500))
    loadTcModems().catch(() => {});
}, 1000);

// ----- Dial-in tab -----
function tcuResult(sel, r) {
  $(sel).hidden = false;
  $(sel).textContent = r.commands.join("\n") + "\n\n" + (r.errors?.length
    ? "ERRORS:\n" + r.errors.map((x) => x.command + " → " + x.output).join("\n")
    : "✓ done");
}
async function loadTcUsers() {
  const [u, m] = await Promise.all([api("/api/tc/users"),
                                    api("/api/tc/modems").catch(() => ({ connections: [], modems: [] }))]);
  renderTcConnections(m.connections || [], m.modems || []);
  $("#tcu-count").textContent = u.users.length + " user(s)";
  $("#tcu-users tbody").innerHTML = u.users.map((x) => `<tr>
    <td class="mono">${esc(x.name)}</td><td>${esc(x.types.join(", ").toLowerCase())}</td>
    <td>${esc(x.network_service || x.login_service)}</td>
    <td class="${x.disabled ? "err" : x.status === "ACTIVE" ? "ok" : "hint"}">${x.disabled ? "disabled" : x.status === "ACTIVE" ? "connected" : "enabled"}</td>
    <td>${x.name === "default" ? "" : `
      <button class="small" data-tcpw="${esc(x.name)}">password</button>
      <button class="small" data-tctoggle="${esc(x.name)}" data-on="${!x.disabled}">${x.disabled ? "enable" : "disable"}</button>
      ${x.name === "adm" ? "" : `<button class="small danger" data-tcdel="${esc(x.name)}">delete</button>`}`}</td>
  </tr>`).join("") || `<tr><td colspan="5" class="hint">no users</td></tr>`;
  const act = async (b, body) => busy(b, async () => {
    const r = await api("/api/tc/users", { body });
    tcuResult("#tcu-out", r);
    toast(r.ok ? `${body.name}: ${body.action} done` : "failed", !r.ok);
    await loadTcUsers();
  });
  $$("#tcu-users [data-tcpw]").forEach((b) => b.addEventListener("click", () => {
    const pw = prompt(`New password for ${b.dataset.tcpw}:`);
    if (pw) act(b, { action: "password", name: b.dataset.tcpw, password: pw });
  }));
  $$("#tcu-users [data-tctoggle]").forEach((b) => b.addEventListener("click", () =>
    act(b, { action: b.dataset.on === "true" ? "disable" : "enable", name: b.dataset.tctoggle })));
  $$("#tcu-users [data-tcdel]").forEach((b) => b.addEventListener("click", () => {
    if (confirm(`Delete dial-in user ${b.dataset.tcdel}?`)) act(b, { action: "delete", name: b.dataset.tcdel });
  }));
  const p = u.pools;
  $("#tcu-pools").innerHTML = p.columns.length
    ? `<table><thead><tr>${p.columns.map((c) => `<th>${esc(c)}</th>`).join("")}<th></th></tr></thead>
       <tbody>${p.rows.map((r) => `<tr>${r.map((c) => `<td class="mono">${esc(c)}</td>`).join("")}
         <td><button class="small danger" data-tcpdel="${esc(r[0])}">delete</button></td></tr>`).join("")}</tbody></table>`
    : `<pre class="mono-block">${esc(p.raw || "no pools")}</pre>`;
  $$("#tcu-pools [data-tcpdel]").forEach((b) => b.addEventListener("click", () => {
    const name = b.dataset.tcpdel;
    if (!confirm(`Delete the address pool ${name}? Callers who get their address from it can't connect without another one.`)) return;
    busy(b, async () => {
      const r = await api("/api/tc/pools", { body: { action: "delete", name } });
      tcuResult("#tcp-out", r);
      toast(r.ok ? "pool deleted" : "failed", !r.ok);
      await loadTcUsers();
    });
  }));
  $("#tcu-sessions").innerHTML = u.sessions.map((s) =>
    `<span class="tag mono">${esc(s.name)} · ${esc(s.conn_type)} ${esc(s.prot_type)}</span>`).join(" ") || "none";
}
$("#tcu-refresh").addEventListener("click", (e) => busy(e.target, loadTcUsers));
$("#tcu-add").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/tc/users", { body: { action: "add",
    name: $("#tcu-name").value.trim(), password: $("#tcu-pw").value,
    types: $("#tcu-type").value.split(",") } });
  tcuResult("#tcu-out", r);
  if (r.ok) { $("#tcu-name").value = $("#tcu-pw").value = ""; toast("user added"); }
  await loadTcUsers();
}));
$("#tcp-add").addEventListener("click", (e) => busy(e.target, async () => {
  const r = await api("/api/tc/pools", { body: { action: "add",
    name: $("#tcp-name").value.trim(), start: $("#tcp-start").value.trim(),
    size: Number($("#tcp-size").value) } });
  tcuResult("#tcp-out", r);
  if (r.ok) toast("pool added");
  await loadTcUsers();
}));
