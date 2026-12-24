"use strict";
// ---------- account page (the initials, top right) ----------
let ME = null;               // {name, admin}, or null while sign-in is off

function showAvatar(user) {
  ME = user;
  const b = $("#btn-avatar");
  b.textContent = user ? user.name.replace(/[^a-z0-9]/g, "").slice(0, 2).toUpperCase() : "?";
  b.title = user ? `${user.name}: password, users, log out` : "Sign-in is off: set up a user";
  b.classList.toggle("nobody", !user);
}

async function loadAccount() {
  const d = await api("/api/account");
  showAvatar(d.user);
  $("#ac-me").hidden = !d.user;
  $("#ac-first").hidden = !!d.user;
  $("#ac-users").hidden = !d.users;
  if (d.user) {
    $("#ac-name").textContent = d.user.name;
    $("#ac-role").textContent = d.user.admin ? "admin" : "";
  }
  $("#ac-table tbody").innerHTML = (d.users || []).map((u) => `
    <tr><td>${esc(u.name)}${u.name === d.user.name ? ' <span class="hint">(you)</span>' : ""}</td>
      <td><label class="checkbox"><input type="checkbox" data-admin="${esc(u.name)}"
        ${u.admin ? "checked" : ""}> manages users</label></td>
      <td>${u.last_login ? new Date(u.last_login * 1000).toLocaleString() : "never"}</td>
      <td>${u.must_change ? "temporary password" : ""}</td>
      <td style="text-align:right">${u.name === d.user.name ? "" : `
        <button class="small" data-reset="${esc(u.name)}">Reset password</button>
        <button class="small danger" data-remove="${esc(u.name)}">Remove</button>`}</td></tr>`).join("");
  $("#ac-apphost").value = d.app_host;
  $("#ac-https").checked = d.https;
}

function showTemp(name, password) {
  $("#ac-temp").hidden = false;
  $("#ac-temp-name").textContent = name;
  $("#ac-temp-pw").textContent = password;
}

function twice(a, b) {
  const pw = $(a).value;
  if (pw !== $(b).value) throw new Error("the two passwords don't match");
  return pw;
}

// Enter in a field presses the form's button
function onSubmit(form, fn) {
  $(form).addEventListener("submit", (e) => {
    e.preventDefault();
    busy($(form + " button"), fn).catch(() => {});
  });
}

onSubmit("#ac-pw-form", async () => {
  await api("/api/account/password", { body: { current: $("#ac-cur").value,
                                               new: twice("#ac-new", "#ac-new2") } });
  $("#ac-pw-form").reset();
  toast("password changed; your other browsers have to sign in again");
});

onSubmit("#ac-first-form", async () => {
  await api("/api/users", { body: { name: $("#ac-first-name").value,
                                    password: twice("#ac-first-pw", "#ac-first-pw2") } });
  $("#ac-first-form").reset();
  toast("sign-in is on");
  await loadAccount();
});

onSubmit("#ac-add-form", async () => {
  const name = $("#ac-add-name").value.trim().toLowerCase();
  const r = await api("/api/users", { body: { name, admin: $("#ac-add-admin").checked } });
  $("#ac-add-form").reset();
  showTemp(name, r.password);
  await loadAccount();
});

$("#ac-table").addEventListener("click", (e) => {
  const { reset, remove } = e.target.dataset;
  if (reset && confirm(`Give ${reset} a temporary password? The old one stops working right away.`))
    busy(e.target, async () => {
      const r = await api("/api/users/" + encodeURIComponent(reset), { body: { reset: true } });
      showTemp(reset, r.password);
      await loadAccount();
    }).catch(() => {});
  if (remove && confirm(`Remove ${remove}? They are signed out right away.`))
    busy(e.target, async () => {
      await api("/api/users/" + encodeURIComponent(remove), { method: "DELETE" });
      $("#ac-temp").hidden = true;
      toast(`${remove} removed`);
      await loadAccount();
    }).catch(() => {});
});

$("#ac-table").addEventListener("change", async (e) => {
  const name = e.target.dataset.admin;
  if (!name) return;
  try {
    await api("/api/users/" + encodeURIComponent(name), { body: { admin: e.target.checked } });
  } catch (err) { toast(err.message, true); }
  await loadAccount();
});

$("#ac-web-save").addEventListener("click", (e) =>
  busy(e.target, async () => {
    const r = await api("/api/account/webapp", { body: {
      https: $("#ac-https").checked, app_host: $("#ac-apphost").value } });
    toast(r.restart ? "saved; restart the app for the HTTPS change" : "saved");
  }).catch(() => {})
);

$("#btn-logout").addEventListener("click", async () => {
  await api("/api/logout", { body: {} }).catch(() => {});
  location.href = "/login.html";
});
