/* New batch, setup and group notes pages: file choice summary, drop zone, upload auto-submit,
   GPT base URL line, long source tables, and reload while group notes resolve. */
(function () {
  "use strict";

  function plural(count, word) {
    return count + " " + word + (count === 1 ? "" : "s");
  }

  function summarize(form) {
    var summary = form.querySelector("[data-file-summary]");
    if (!summary) return;
    var count = 0;
    form.querySelectorAll('input[type="file"]').forEach(function (input) {
      count += input.files ? input.files.length : 0;
    });
    if (count) summary.textContent = plural(count, "file") + " chosen.";
  }

  function submitUploads(form) {
    if (!form.hasAttribute("data-auto-submit")) return;
    if (typeof form.requestSubmit === "function") form.requestSubmit();
    else form.submit();
  }

  /* File inputs: show what was chosen; setup uploads submit on choice. */
  document.querySelectorAll('form input[type="file"]').forEach(function (input) {
    input.addEventListener("change", function () {
      var form = input.form;
      summarize(form);
      if (input.files && input.files.length) submitUploads(form);
    });
  });

  /* Drop zones: dropped files go into the zone's own file input. */
  document.querySelectorAll("[data-dropzone]").forEach(function (zone) {
    var input = zone.querySelector('input[type="file"]');
    if (!input) return;
    ["dragenter", "dragover"].forEach(function (name) {
      zone.addEventListener(name, function (event) {
        event.preventDefault();
        zone.classList.add("dropzone--active");
      });
    });
    ["dragleave", "drop"].forEach(function (name) {
      zone.addEventListener(name, function () { zone.classList.remove("dropzone--active"); });
    });
    zone.addEventListener("drop", function (event) {
      event.preventDefault();
      if (!event.dataTransfer || !event.dataTransfer.files.length) return;
      try {
        input.files = event.dataTransfer.files;
      } catch (error) {
        return;
      }
      summarize(input.form);
      submitUploads(input.form);
    });
  });

  /* The GPT base URL line shows only when GPT is API. */
  var baseUrl = document.getElementById("gpt-base-url");
  document.querySelectorAll("[data-gpt-access]").forEach(function (radio) {
    radio.addEventListener("change", function () {
      if (baseUrl && radio.checked) baseUrl.hidden = radio.value !== "api";
    });
  });

  /* Long source tables: show the first rows, with a toggle for the rest. */
  document.querySelectorAll("table[data-collapse-rows]").forEach(function (table) {
    var limit = parseInt(table.getAttribute("data-collapse-rows"), 10) || 10;
    var rows = Array.prototype.slice.call(table.tBodies[0] ? table.tBodies[0].rows : []);
    var wrap = table.closest(".table-wrap");
    var toggle = wrap && wrap.querySelector("[data-rows-toggle]");
    var label = wrap && wrap.querySelector("[data-rows-label]");
    if (!toggle || rows.length <= limit) return;
    var total = rows.length;
    function show(all) {
      rows.forEach(function (row, index) { row.hidden = !all && index >= limit; });
      toggle.setAttribute("aria-expanded", all ? "true" : "false");
      toggle.textContent = all ? "Show fewer rows" : "Show all rows";
      if (label) label.textContent = all ? plural(total, "row") : "Rows 1–" + limit + " of " + total;
    }
    toggle.hidden = false;
    toggle.addEventListener("click", function () {
      show(toggle.getAttribute("aria-expanded") !== "true");
    });
    show(false);
  });

  /* While the group notes resolve, reload the page every few seconds. */
  var waiting = document.querySelector("[data-reload-after]");
  if (waiting) {
    var seconds = parseInt(waiting.getAttribute("data-reload-after"), 10) || 5;
    setTimeout(function () { window.location.reload(); }, seconds * 1000);
  }
})();
