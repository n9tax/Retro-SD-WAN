"use strict";
// ---------- home and show server ----------
const TW_OFF = new Set();            // unchecked by hand: stays so when the list is read again
let TW_ROLE = null;

const twAgo = (t) => {
  if (!t) return "never";
  const s = Math.max(0, Date.now() / 1000 - t);
  return s < 90 ? "just now" : s < 5400 ? `${Math.round(s / 60)} minutes ago` : new Date(t * 1000).toLocaleString();
};

// -> [the badge, its colour, the sentence on the page]
function twWords(d) {
  if (d.role === "home") {
    const badge = d.waiting ? `Show: ${d.waiting} to review` : d.there ? "Show: in step" : "Show: away";
    const text = d.there ? "The show server is here and on standby." :
      d.last_ok ? `The show server is away. Last heard from it: ${twAgo(d.last_ok)}.` : "The show server hasn't been in touch yet.";
    return [badge, d.waiting ? "off" : d.there ? "on" : "", text + (d.waiting ? " These changes were made on it:" :
      d.there ? " Both servers have the same settings." : "")];
  }
  if (d.role === "show") {
    const waits = d.waiting ? ` Changes made here that wait for a yes on the home server: ${d.waiting}.` : "";
    return d.active ? ["SHOW: in charge", "off", "This is the show server, and it is in charge: the home server doesn't answer. " +
        "What you change here is offered to the home server when you're back."] :
      ["SHOW: standby", d.error ? "" : "on", "This is the show server, on standby. " + (d.error ? `The home server doesn't answer (${d.error}).` :
        `Last checked with home: ${twAgo(d.last_ok)}.`) + waits];
  }
  return ["", "", "This server is on its own."];
}

function drawTwin(d) {
  const [badge, kind, text] = twWords(d), b = $("#twin-badge");
  b.hidden = !d.role;
  b.textContent = badge;
  b.classList.toggle("on", kind === "on");
  b.classList.toggle("off", kind === "off");
  $("#tw-state").textContent = text;
  const its = d.items || [];
  $("#tw-buttons").hidden = !its.length || !d.admin;
  const html = its.map((i) => `<label class="tw-item"><input type="checkbox" value="${esc(i.id)}"
      ${TW_OFF.has(i.id) ? "" : "checked"} ${d.admin ? "" : "disabled"}>
    <div><b>${esc(i.title)}</b> <span class="tw-kind tw-${esc(i.kind)}">${esc(i.kind)}</span>
      ${i.lines.map((l) => `<div class="hint">${esc(l)}</div>`).join("")}</div></label>`).join("");
  if ($("#tw-list").dataset.html !== html) {      // don't redraw under someone's mouse
    $("#tw-list").innerHTML = html;
    $("#tw-list").dataset.html = html;
  }
  $("#tw-setup").hidden = !d.admin;
  if (TW_ROLE !== d.role) {                       // nor while somebody fills in the form
    TW_ROLE = d.role;
    $("#tw-role").value = d.role;
    $("#tw-peer").value = d.peer;
    twForm();
  }
}

function twForm() {
  const r = $("#tw-role").value;
  $("#tw-peer-l").hidden = $("#tw-key-l").hidden = r !== "show";
  $("#tw-show-key").hidden = r !== "home" || TW_ROLE !== "home";
  $("#tw-key-out").hidden = true;
}

async function loadTwin() { drawTwin(await api("/api/twin")); }

$("#tw-role").addEventListener("change", twForm);
$("#tw-list").addEventListener("change", (e) => {
  if (e.target.checked) TW_OFF.delete(e.target.value); else TW_OFF.add(e.target.value);
});

async function twDecide(what) {
  const ids = $$("#tw-list input:checked").map((x) => x.value);
  if (!ids.length) throw new Error("check at least one");
  const d = await api("/api/twin/decide", { body: { [what]: ids } });
  drawTwin(d);
  if (d.wrong.length) throw new Error(d.wrong.join("; "));
  toast(what === "take" ? "taken over" : "thrown away; the show server drops them, too");
}

$("#tw-take").addEventListener("click", (e) => busy(e.target, () => twDecide("take")).catch(() => {}));
$("#tw-leave").addEventListener("click", (e) => {
  const n = $$("#tw-list input:checked").length;
  if (n && !confirm(`Throw away ${n} ${n === 1 ? "change" : "changes"} made at the show?`)) return;
  busy(e.target, () => twDecide("leave")).catch(() => {});
});

onSubmit("#tw-form", async () => {
  const role = $("#tw-role").value;
  const d = await api("/api/twin", { body: { role, peer: $("#tw-peer").value, key: $("#tw-key").value } });
  TW_ROLE = null;
  drawTwin(d);
  $("#tw-key").value = "";
  toast("saved");
});
$("#tw-show-key").addEventListener("click", async () => {
  const d = await api("/api/twin?key=1");
  $("#tw-key-out").textContent = d.key;
  $("#tw-key-out").hidden = false;
});
$("#ac-twin").addEventListener("click", () => $("#twin-badge").click());
