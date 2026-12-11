/* Outputs and summary pages: Run through toggles the binder title, summary progress polling,
   and reopening the approval dialog after a refused submit. Uses window.MarketsRecon from app.js. */
(function () {
  "use strict";
  var MR = window.MarketsRecon || {};

  /* Summary plan form: the binder title applies only when Run through is Word binder. */
  var form = document.querySelector("[data-summary-form]");
  if (form) {
    var title = form.querySelector("#binder-title");
    var sync = function () {
      var checked = form.querySelector("input[data-through]:checked");
      if (title) title.disabled = !checked || checked.value !== "binder";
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

  /* Running summary: poll progress and update the stage rows; reload when the run ends. */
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
      var calls = section.querySelector("[data-summary-calls]");
      if (calls && data.calls) {
        var parts = calls.textContent.split(" · ").filter(function (part) { return !/calls used$/.test(part); });
        parts.push(data.calls);
        var text = parts.join(" · ");
        if (calls.textContent !== text) calls.textContent = text;
      }
      if (!data.running) {
        window.location.reload();
        return false;
      }
      return true;
    });
  }
})();
