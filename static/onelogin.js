"use strict";
// ---------- Security tab: one login for every router and switch ----------
let OL = [];             // [{id, name, look: {users, remove, problem, note} | null, error}]

// a few at a time: each one is a sign-in and a read of the whole configuration
async function olEach(list, f) {
  const todo = [...list];
  await Promise.all([1, 2, 3, 4].map(async () => { while (todo.length) await f(todo.shift()); }));
}
const olCell = (d) => $(`#ol-table tr[data-ol="${CSS.escape(d.id)}"]`).lastElementChild;
function olSay(d, text, good) {
  const c = olCell(d);
  c.textContent = text;
  c.className = good === true ? "ca-ok" : good === false ? "ca-fail" : "";
}
const olPicked = () => OL.filter((d) => $(`#ol-table input[data-ol-pick="${CSS.escape(d.id)}"]`)?.checked);
function olCount() {
  const n = olPicked().length;
  $("#ol-go").disabled = !n;
  $("#ol-go").textContent = `Set this login on ${n} device${n === 1 ? "" : "s"}`;
}

$("#ol-look").addEventListener("click", (e) => busy(e.target, async () => {
  const user = $("#ol-user").value.trim();
  OL = (await api("/api/security/login")).devices;
  $("#ol-result").hidden = false;
  $("#ol-go").disabled = true;
  $("#ol-table tbody").innerHTML = OL.map((d) => `<tr data-ol="${esc(d.id)}"><td><input type="checkbox" data-ol-pick="${esc(d.id)}" disabled></td>
    <td>${esc(d.name)}</td><td class="mono"></td><td>asking…</td></tr>`).join("");
  await olEach(OL, async (d) => {
    try {
      const l = d.look = await api("/api/security/login", { body: { router: d.id, user, preview: true } });
      const row = olCell(d).parentElement;
      row.cells[2].textContent = l.users.join(", ") || "none";
      const box = row.querySelector("input");
      box.disabled = !!l.problem;
      box.checked = !l.problem && !l.note;
      olSay(d, l.problem || `${l.users.includes(user) ? `new password for ${user}` : `add ${user}`}` +
        `${l.remove.length ? `, delete ${l.remove.join(", ")}` : ""}${l.note ? `. Careful: ${l.note}` : ""}`, l.problem ? false : undefined);
    } catch (x) { olSay(d, `left alone, it can't be reached: ${x.message}`, false); }
  });
  olCount();
}).catch(() => {}));
$("#ol-table").addEventListener("change", olCount);
// what was checked was for the name typed then
$("#ol-user").addEventListener("input", () => { $("#ol-result").hidden = true; });

$("#ol-go").addEventListener("click", async (e) => {
  const user = $("#ol-user").value.trim(), password = $("#ol-pw").value, enable = $("#ol-enable").checked, list = olPicked();
  if (!password) return toast("type the new password", true);
  if (password !== $("#ol-pw2").value) return toast("the two passwords aren't the same", true);
  const gone = list.filter((d) => d.look.remove.length).map((d) => `${d.name}: ${d.look.remove.join(", ")}`);
  if (!confirm(`Set the login ${user} on ${list.length} device${list.length === 1 ? "" : "s"}` +
    `${enable ? ", and the enable secret to the same password" : ""}?\n\n` +
    `${gone.length ? `These local users are deleted:\n${gone.join("\n")}\n\n` : ""}Each device is saved after it works.`)) return;
  let bad = 0;
  await busy(e.target, () => olEach(list, async (d) => {
    olSay(d, "changing and trying it…");
    try {
      const r = await api("/api/security/login", { body: { router: d.id, user, password, enable } });
      if (!r.ok) bad++;
      if (r.ok) olCell(d).parentElement.cells[2].textContent = user;
      olSay(d, r.ok ? `done, tried and saved${r.removed.length ? `; deleted ${r.removed.join(", ")}` : ""}`
        : r.error + (r.undone ? ". Nothing changed, the old login still works." : ""), r.ok);
    } catch (x) { bad++; olSay(d, x.message, false); }
    const box = olCell(d).parentElement.querySelector("input");
    box.checked = false;
  })).catch(() => {});
  olCount();
  if (!bad) $("#ol-pw").value = $("#ol-pw2").value = "";
  toast(bad ? `${bad} of ${list.length} didn't finish, see the list` : `${user} is the login on ${list.length} device${list.length === 1 ? "" : "s"}`, !!bad);
});
