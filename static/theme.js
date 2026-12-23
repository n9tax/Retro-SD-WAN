// Loaded in <head>, before anything paints, so the page doesn't flash dark
// first. The theme is this browser's own choice.
(function () {
  var t = "dark";
  try { t = localStorage.getItem("retro_theme") || t; } catch (e) {}
  document.documentElement.setAttribute("data-theme", t);
})();
