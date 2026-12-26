"use strict";
// ---------- RADIUS: who may dial in, who may into the gear ----------
let RD = null;
const rdWhen = (t) => t ? new Date(t * 1000).toLocaleString([], { dateStyle: "short", timeStyle: "short" }) : "";
const rdSecs = (s) => s == null ? "" : s >= 3600 ? `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min` : s >= 60 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${s} s`;
const rdBytes = (b) => b == null ? "?" : b >= 1e6 ? (b / 1e6).toFixed(1) + " MB" : b >= 1e3 ? Math.round(b / 1e3) + " kB" : b + " B";
const rdMay = (u) => u.kind === "dialup" ? "dial in" : u.level === 15 ? "manage gear" : `look at gear (level ${u.level})`;

async function loadRadius() {
  const d = RD = await api("/api/radius");
  const st = $("#rd-state");
  st.textContent = d.running ? "on" : d.error || "off";
  st.className = "tc-pill " + (d.running ? "good" : d.error ? "bad" : "");
  $("#rd-switch").textContent = d.enabled ? "Switch off" : "Switch on";
  ["#rd-switch", "#rd-add", "#rd-gear", "#rd-gear2"].forEach((s) => { $(s).hidden = !d.admin; });
  const ign = Object.entries(d.ignored);
  $("#rd-ignored").hidden = !ign.length;
  $("#rd-ignored").textContent = ign.map(([ip, x]) => `Got no answer: ${ip} (${x.why}, ${rdWhen(x.t)})`).join("  ·  ");
  const rows = (sel, list, f, cols, none) => {
    $(sel + " tbody").innerHTML = list.map(f).join("") || `<tr><td colspan="${cols}" class="hint">${none}</td></tr>`;
  };
  const now = Date.now() / 1000;
  rows("#rd-users", d.users, (u) => `<tr><td class="mono">${esc(u.name)}</td><td>${esc(rdMay(u))}${u.ip ? ` as ${esc(u.ip)}` : ""}</td><td>${esc(u.note || "")}</td>
    <td>${u.disabled ? "switched off" : !u.expires ? "always" : u.expires < now ? "expired" : rdWhen(u.expires)}</td><td>${rdWhen(u.last_login) || "never"}</td>
    <td>${d.admin ? `${u.kind === "dialup" ? `<button class="small" data-rd="show" data-name="${esc(u.name)}">Password</button> ` : ""}
      <button class="small" data-rd="reset" data-name="${esc(u.name)}">New password</button>
      <button class="small" data-rd="${u.disabled ? "enable" : "disable"}" data-name="${esc(u.name)}">Switch ${u.disabled ? "on" : "off"}</button>
      <button class="small danger" data-rd="remove" data-name="${esc(u.name)}">Remove</button>` : ""}</td></tr>`, 6, "nobody yet");
  rows("#rd-clients", d.clients, (c) => `<tr><td class="mono">${esc(c.address)}</td><td>${esc(c.name)}</td><td>${c.kind === "gear" ? "managing it" : "dialing in"}</td>
    <td>${d.admin ? `<button class="small danger" data-rd="client" data-name="${esc(c.address)}">Remove</button>` : ""}</td></tr>`, 4, "nothing yet");
  $("#rd-chassis").innerHTML = d.chassis.map((c) =>
    `<button class="accent small" data-rd="chassis" data-name="${esc(c.id)}">${c.done ? "Set up again" : "Set up"} ${esc(c.name)}</button>`).join(" ");
  const dev = $("#rd-dev").value;
  $("#rd-dev").innerHTML = d.gear.map((x) => `<option value="${esc(x.id)}">${esc(x.name)}${x.done ? " (done)" : ""}</option>`).join("");
  if (d.gear.some((x) => x.id === dev)) $("#rd-dev").value = dev;
  rows("#rd-sessions", d.sessions, (s) => `<tr><td class="mono">${esc(s.user || "—")}</td><td>${esc(s.client)}</td><td>${esc(s.caller || "")}</td><td class="mono">${esc(s.ip || "")}</td>
    <td>${rdWhen(s.start)}</td><td>${s.stop ? rdSecs(s.secs ?? s.stop - s.start) : "on now"}</td><td>${s.bytes_out == null ? "" : `${rdBytes(s.bytes_out)} / ${rdBytes(s.bytes_in)}`}</td>
    <td>${esc(s.stop ? s.cause || "" : "")}</td></tr>`, 8, "no calls yet");
  rows("#rd-logins", d.logins, (l) => `<tr><td>${rdWhen(l.t)}</td><td class="mono">${esc(l.user)}</td><td>${esc(l.client)}</td><td>${esc(l.caller || "")}</td>
    <td style="color:var(--${l.ok ? "green" : "red"})">${l.ok ? "signed in" : esc(l.reason)}</td></tr>`, 5, "no sign-ins yet");
}

// A secret in the text is dots until Show, and dots again after half a minute.
let RD_HIDE = 0;
function rdTell(text, secret) {
  const show = (on) => {
    clearTimeout(RD_HIDE);
    $("#rd-told").textContent = !text ? "" : !secret ? text : text.replace("{}", () => on ? secret : "••••••••");
    $("#rd-told-show").textContent = on ? "Hide" : "Show";
    $("#rd-told-show").onclick = () => show(!on);
    if (on) RD_HIDE = setTimeout(show, 30000, false);
  };
  $("#rd-told").hidden = $("#rd-told-btns").hidden = !text;
  $("#rd-told-show").hidden = !secret;
  show(false);
}
$("#rd-told-close").addEventListener("click", () => rdTell());
const rdUser = (body) => api("/api/radius/users", { body });

$("#rd-refresh").addEventListener("click", (e) => busy(e.target, loadRadius).catch(() => {}));
$("#rd-switch").addEventListener("click", async (e) => {
  if (RD.enabled && !confirm("Switch it off? Nobody on this list can dial in then; routers fall back to their own users.")) return;
  const ok = await busy(e.target, () => api("/api/radius/server", { body: { on: !RD.enabled } })).catch(() => null);
  if (ok) await loadRadius();
});
$("#rd-add-btn").addEventListener("click", async (e) => {
  const kind = $("#rd-kind").value, name = $("#rd-name").value.trim().toLowerCase(), days = Number($("#rd-days").value);
  const r = await busy(e.target, () => rdUser({ name, new: true, kind: kind === "dialup" ? kind : "maintainer", level: kind === "viewer" ? 1 : 15,
    password: $("#rd-pw").value, note: $("#rd-note").value, expires: days ? Math.floor(Date.now() / 1000) + days * 86400 : 0 })).catch(() => null);
  if (!r) return;
  if (r.password) rdTell(`${name}   password: {}${kind === "dialup" ? "" : "\nIt can't be looked up again after you close this."}`, r.password);
  else rdTell(`${name} is added, with the password you typed.`);
  $("#rd-name").value = $("#rd-pw").value = "";
  await loadRadius();
});
$("#rd-c-add").addEventListener("click", async (e) => {
  const address = $("#rd-c-addr").value.trim();
  const r = await busy(e.target, () => api("/api/radius/clients", { body: { address, name: $("#rd-c-name").value, kind: $("#rd-c-kind").value, secret: $("#rd-c-secret").value } })).catch(() => null);
  if (!r) return;
  const ports = "Ports: 1812/1813, or 1645/1646 for old gear.";
  if (r.secret) rdTell(`${address}   shared secret: {}\nIt can't be looked up again after you close this. ${ports}`, r.secret);
  else rdTell(`${address} is added, with the secret you typed. ${ports}`);
  $("#rd-c-addr").value = $("#rd-c-name").value = $("#rd-c-secret").value = "";
  await loadRadius();
});
$("#rd-dev-btn").addEventListener("click", async (e) => {
  const device = $("#rd-dev").value, name = RD.gear.find((x) => x.id === device).name;
  const go = (preview) => busy(e.target, () => api("/api/radius/gear", { body: { device, preview } })).catch(() => null);
  const p = await go(true);
  if (!p) return;
  if (!confirm(`${name}: sign-ins ask this server from now on. If it can't be reached, the app's own user on the device still works. ` +
    `A new sign-in is tried first; if that fails, the old way comes back.\n\n${p.commands.join("\n")}`)) return;
  const r = await go(false);
  if (!r) return;
  rdTell(r.ok ? `${name}: done and tried. Press Save to NVRAM for that device to keep it.`
    : `${name}: ${r.error}\n${r.undone ? "The old sign-in is back." : "PUTTING THE OLD SIGN-IN BACK FAILED TOO. Restart the device without saving to undo this."}`);
  await loadRadius();
});
$("#tab-radius").addEventListener("click", async (e) => {
  const what = e.target.dataset?.rd, name = e.target.dataset?.name;
  if (!what) return;
  const run = (f) => busy(e.target, f).catch(() => null);
  if (what === "show") {
    const r = await run(() => api("/api/radius/users/" + encodeURIComponent(name)));
    if (r) rdTell(`${name}   password: {}`, r.password);
    return;
  }
  let r = null;
  if (what === "reset") {
    if (!confirm(`Give ${name} a new password? The old one stops working.`)) return;
    r = await run(() => rdUser({ name, password: "" }));
    if (r) rdTell(`${name}   password: {}`, r.password);
  } else if (what === "enable" || what === "disable") {
    r = await run(() => rdUser({ name, disabled: what === "disable" }));
  } else if (what === "remove") {
    if (!confirm(`Remove ${name}?`)) return;
    r = await run(() => api("/api/radius/users/" + encodeURIComponent(name), { method: "DELETE" }));
  } else if (what === "client") {
    if (!confirm(`Stop answering ${name}?`)) return;
    r = await run(() => api("/api/radius/clients", { method: "DELETE", body: { address: name } }));
  } else if (what === "chassis") {
    if (!confirm("Point this chassis at the RADIUS server and save it? Its own user list keeps working.")) return;
    r = await run(() => api("/api/radius/chassis", { body: { device: name } }));
    if (r) {
      rdTell(r.commands.join("\n") + r.errors.map((x) => `\n${x.command}: ${x.output}`).join(""));
      toast(r.ok ? "set up and saved" : "not done, see above", !r.ok);
    }
  }
  if (r) await loadRadius();
});
