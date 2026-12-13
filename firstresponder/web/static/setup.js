// Setup page: send the browser's time zone with the login form.
(function () {
  "use strict";
  var field = document.querySelector("[data-browser-tz]");
  if (!field) return;
  try {
    var zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (zone) field.value = zone;
  } catch (e) { /* keep UTC */ }
})();
