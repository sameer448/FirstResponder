// FirstResponder web UI behaviour. Loaded as a file so the page can run
// under a Content-Security-Policy without 'unsafe-inline'.
(function () {
  "use strict";

  // Confirm destructive forms: <form data-confirm="Delete this?">
  document.addEventListener("submit", function (e) {
    var msg = e.target.getAttribute && e.target.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) e.preventDefault();
  });

  document.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target.closest("[data-add-row],[data-del-row],[data-up-row],[data-down-row],[data-copy]") : null;
    if (!t) return;
    if (t.hasAttribute("data-add-row")) {
      var table = document.getElementById(t.getAttribute("data-add-row"));
      var tpl = document.getElementById(t.getAttribute("data-add-row") + "-tpl");
      table.querySelector("tbody").appendChild(tpl.content.cloneNode(true));
      e.preventDefault();
    } else if (t.hasAttribute("data-del-row")) {
      t.closest("tr").remove();
      e.preventDefault();
    } else if (t.hasAttribute("data-up-row")) {
      var tr = t.closest("tr");
      if (tr.previousElementSibling) tr.parentNode.insertBefore(tr, tr.previousElementSibling);
      e.preventDefault();
    } else if (t.hasAttribute("data-down-row")) {
      var tr2 = t.closest("tr");
      if (tr2.nextElementSibling) tr2.parentNode.insertBefore(tr2.nextElementSibling, tr2);
      e.preventDefault();
    } else if (t.hasAttribute("data-copy")) {
      var el = document.getElementById(t.getAttribute("data-copy"));
      if (navigator.clipboard && el) {
        navigator.clipboard.writeText(el.value !== undefined ? el.value : el.textContent);
        t.textContent = "Copied";
      }
      e.preventDefault();
    }
  });

  // Show the options box only for select / multi-select custom fields.
  function syncFieldType() {
    var sel = document.getElementById("field-type");
    var box = document.getElementById("field-options");
    if (!sel || !box) return;
    var choice = (sel.getAttribute("data-choice") || "").split(",");
    box.hidden = choice.indexOf(sel.value) === -1;
  }
  document.addEventListener("change", function (e) {
    if (e.target && e.target.id === "field-type") syncFieldType();
  });
  syncFieldType();

  // Tab inserts two spaces in code editors.
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Tab" || !e.target.classList || !e.target.classList.contains("code")) return;
    e.preventDefault();
    var ta = e.target, s = ta.selectionStart, end = ta.selectionEnd;
    ta.value = ta.value.slice(0, s) + "  " + ta.value.slice(end);
    ta.selectionStart = ta.selectionEnd = s + 2;
  });
})();

// "/" focuses the incident search, like most consoles.
document.addEventListener("keydown", function (e) {
  if (e.key !== "/" || e.ctrlKey || e.metaKey || e.altKey) return;
  var t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
  var q = document.getElementById("global-q");
  if (q) { e.preventDefault(); q.focus(); q.select(); }
});

// Filter a long list of people: <input data-filter-for="select-id">. Chosen people stay visible.
document.addEventListener("input", function (e) {
  var id = e.target.getAttribute && e.target.getAttribute("data-filter-for");
  if (!id) return;
  var q = e.target.value.toLowerCase();
  var select = document.getElementById(id);
  if (!select) return;
  for (var i = 0; i < select.options.length; i++) {
    var o = select.options[i];
    o.hidden = !!q && !o.selected && o.text.toLowerCase().indexOf(q) === -1;
  }
});
