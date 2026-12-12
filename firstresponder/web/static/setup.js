// Setup wizard: pre-select the browser's time zone, and filter long lists of people.
(function () {
  "use strict";
  var tz = document.querySelector("select[data-browser-tz]");
  if (tz && tz.value === "UTC") {
    try {
      var zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
      if (zone && tz.querySelector('option[value="' + zone + '"]')) tz.value = zone;
    } catch (e) { /* keep UTC */ }
  }
  document.addEventListener("input", function (e) {
    var id = e.target.getAttribute && e.target.getAttribute("data-filter-for");
    if (!id) return;
    var q = e.target.value.toLowerCase();
    var select = document.getElementById(id);
    for (var i = 0; i < select.options.length; i++) {
      var o = select.options[i];
      o.hidden = q && !o.selected && o.text.toLowerCase().indexOf(q) === -1;
    }
  });
})();
