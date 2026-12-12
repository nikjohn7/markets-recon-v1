/* Outputs and summary pages: the Write summaries choice turns the Word report title on or off and
   shows its recommended safety cap, summary progress polling, and reopening a dialog after a
   refused submit. Uses window.MarketsRecon from app.js. */
(function () {
  "use strict";
  var MR = window.MarketsRecon || {};

  /* Write summaries form: the report title applies only to the Word report choice, and the
     recommended safety cap follows the choice. */
  var form = document.querySelector("[data-summary-form]");
  if (form) {
    var title = form.querySelector("#report-title");
    var recommended = form.querySelector("[data-recommended-limit]");
    var sync = function () {
      var checked = form.querySelector("input[data-through]:checked");
      if (title) title.disabled = !checked || checked.value !== "binder";
      if (recommended && checked && checked.getAttribute("data-limit")) {
        recommended.textContent = checked.getAttribute("data-limit");
      }
    };
    form.querySelectorAll("input[data-through]").forEach(function (input) {
      input.addEventListener("change", sync);
    });
    sync();
  }

  /* Reopen a dialog whose submit was refused, so its error banner is seen. */
  var reopen = document.querySelector("[data-reopen-dialog]");
  if (reopen && MR.openDialog) {
    MR.openDialog(reopen.getAttribute("data-reopen-dialog"), null);
  }

  /* Running summary: poll progress and update the step rows; reload when it ends. */
  var section = document.querySelector("[data-summary-progress]");
  if (section && MR.pollJSON) {
    var url = section.getAttribute("data-summary-progress");
    MR.pollJSON(url, 3000, function (data) {
      (data.stages || []).forEach(function (stage) {
        var row = section.querySelector('[data-stage="' + stage.stage + '"]');
        if (!row) return;
        var fill = row.querySelector("[data-stage-fill]");
        if (fill) fill.style.width = stage.percent + "%";
        var count = row.querySelector("[data-stage-count]");
        if (count && count.textContent !== stage.counts) count.textContent = stage.counts;
        var chip = row.querySelector("[data-stage-chip] .chip");
        if (chip) {
          chip.className = "chip chip--" + stage.colour;
          var text = chip.querySelector("span:last-child");
          if (text) text.textContent = stage.status_label;
        }
      });
      if (!data.running) {
        window.location.reload();
        return false;
      }
      MR.updateUsage(data.usage_html);
      return true;
    });
  }
})();
