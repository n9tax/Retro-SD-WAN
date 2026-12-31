"use strict";
// ---------- boot ----------
// Loaded last: the tabs' loaders live in the other scripts.
const TAB_LOADERS = {
  dashboard: async () => {
    await loadState();
    loadExtGrid().catch(() => {});
    loadTrafficPanel().catch(() => {});
  },
  t1: loadT1,
  ethernet: loadEthernet,
  ospf: loadOspf,
  dns: loadDns,
  tc: loadTc,
  tcusers: loadTcUsers,
  tcset: loadTcSettings,
  radius: loadRadius,
  logs: loadLogs,
  pbxlines: loadPbxLines,
  pbxroutes: loadPbxRoutes,
  pbxflow: loadPbxFlow,
  pbxmail: loadPbxMail,
  routing: loadPeers,
  callaudit: loadCallAudit,
  phones: loadPhones,
  ports: async () => { await loadPorts(); loadDsp().catch(() => {
    $("#dsp-out").textContent = "couldn't read DSP info"; }); },
  netmap: loadNetmap,
  unifi: loadUnifiTab,
  ufclients: loadUnifiClientsTab,
  ufnets: loadUnifiNets,
  uffw: loadUnifiNets,
  capture: loadCapture,
  ivr: loadIvr,
  switch: loadSwitch,
  security: loadSecurity,
  billing: loadBilling,
  config: loadRaw,
  backups: loadBackups,
  account: loadAccount,
  twin: loadTwin,
  settings: async () => { await loadSettings(); loadUnifi().catch(() => {}); },
};

(async () => {
  try {
    try { sessionStorage.removeItem("retro_hash"); } catch {}
    const tab = location.hash.slice(1);          // read before a tab click rewrites it
    await loadDevices();
    const want = $$(TAB_BUTTONS).find((b) =>
      b.dataset.tab === tab && b.style.display !== "none");
    if (want && tab !== "dashboard") {
      want.click();                              // #netmap etc. opens that tab
      loadState().catch(() => {});
    } else {
      await TAB_LOADERS.dashboard();
    }
  } catch (e) { toast(e.message, true); }
  setInterval(() => loadState().catch(() => {}), 30000);
  loadTwin().catch(() => {});
  setInterval(() => loadTwin().catch(() => {}), 20000);
  setInterval(() => loadDevices().catch(() => {}), 30000);   // another browser may have added one
  extTimer = setInterval(extTick, 3000);
  trSchedule();
})();
