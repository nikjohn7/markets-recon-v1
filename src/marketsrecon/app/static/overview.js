/* Batch overview: unit filters, the approval summary line, a dialog reopened after a refused
   action, and progress polling while the batch runs. Needs app.js (window.MarketsRecon). */
(function () {
  "use strict";

  var root = document.getElementById("overview");
  if (!root || !window.MarketsRecon) return;
  var POLL_MS = 3000;

  /* ------------------------------------------------------------ unit filters */

  var currentFilter = "all";

  function applyFilter() {
    var table = document.querySelector("[data-units-table]");
    if (!table) return;
    var rows = table.querySelectorAll("tbody tr[data-unit]");
    var shown = 0;
    rows.forEach(function (row) {
      var visible = currentFilter === "all" || row.getAttribute("data-status") === currentFilter;
      row.hidden = !visible;
      if (visible) shown += 1;
    });
    var footer = document.querySelector("[data-unit-footer]");
    if (footer) {
      var total = rows.length;
      footer.textContent = "Showing " + formatCount(shown) + " of " + formatCount(total) +
        (total === 1 ? " unit." : " units.");
    }
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-unit-filters] [data-filter]");
    if (!button) return;
    currentFilter = button.getAttribute("data-filter");
    button.parentElement.querySelectorAll("[data-filter]").forEach(function (other) {
      other.setAttribute("aria-pressed", other === button ? "true" : "false");
    });
    applyFilter();
  });

  function formatCount(value) {
    if (value === null || value === undefined || value === "") return "—";
    var number = Number(value);
    return isFinite(number) ? number.toLocaleString("en-US") : String(value);
  }

  /* ------------------------------------------------- approval summary line */

  var approvalForm = document.querySelector("[data-approval-form]");
  if (approvalForm) {
    var limitInput = approvalForm.querySelector("[name=call_limit]");
    var workersInput = approvalForm.querySelector("[name=workers]");
    var desc = document.getElementById("approve-dialog-desc");
    var updateSummary = function () {
      if (!desc) return;
      var digits = (limitInput.value || "").replace(/[,\s]/g, "");
      var limit = /^\d+$/.test(digits) ? formatCount(Number(digits)) : "—";
      var workers = (workersInput.value || "").trim() || "—";
      desc.textContent = approvalForm.getAttribute("data-units-text") + ". Call limit " + limit + ". " +
        approvalForm.getAttribute("data-access-text") + " Workers: " + workers + ".";
    };
    limitInput.addEventListener("input", updateSummary);
    workersInput.addEventListener("input", updateSummary);
  }

  /* ------------------------------------- reopen a dialog after a refusal */

  var reopen = root.getAttribute("data-open-dialog");
  if (reopen) window.MarketsRecon.openDialog(reopen, null);

  /* ------------------------------------------------------------- polling */

  if (root.getAttribute("data-state") !== "running") return;
  var initialFailed = root.getAttribute("data-failed-documents");

  function setText(selector, text) {
    var element = document.querySelector(selector);
    if (element && text !== null && text !== undefined && element.textContent !== text) {
      element.textContent = text;
    }
  }

  function chip(label, colour) {
    var outer = document.createElement("span");
    outer.className = "chip chip--" + colour;
    var dot = document.createElement("span");
    dot.className = "chip__dot";
    dot.setAttribute("aria-hidden", "true");
    var text = document.createElement("span");
    text.textContent = label;
    outer.appendChild(dot);
    outer.appendChild(text);
    return outer;
  }

  function updateUnits(units) {
    units.forEach(function (unit) {
      var row = document.querySelector('tr[data-unit="' + CSS.escape(unit.unit_id) + '"]');
      if (!row) return;
      if (row.getAttribute("data-status") !== unit.status) {
        row.setAttribute("data-status", unit.status);
        var cell = row.querySelector('[data-cell="status"]');
        if (cell) cell.replaceChildren(chip(unit.label, unit.colour));
      }
      ["step", "calls", "duration", "reason"].forEach(function (name) {
        var target = row.querySelector('[data-cell="' + name + '"]');
        if (target && target.textContent !== unit[name]) target.textContent = unit[name];
      });
    });
  }

  function updateCounts(counts, total) {
    Object.keys(counts).forEach(function (state) {
      var value = counts[state];
      var stat = document.querySelector('[data-count-stat="' + state + '"]');
      if (stat) {
        stat.hidden = !value;
        setText('[data-count="' + state + '"]', formatCount(value));
      }
      var button = document.querySelector('[data-unit-filters] [data-filter="' + state + '"]');
      if (button) {
        button.hidden = !value && button.getAttribute("aria-pressed") !== "true";
        setText('[data-filter-count="' + state + '"]', formatCount(value));
      }
    });
    setText('[data-filter-count="all"]', formatCount(total));
    setText("[data-stop-units]", formatCount(counts.done) + " done · " + formatCount(counts.running) +
      " running · " + formatCount(counts.queued) + " queued");
  }

  function updateStages(stages) {
    var items = document.querySelectorAll(".stepper__item");
    stages.forEach(function (stage, index) {
      var item = items[index];
      if (!item || !stage.label) return;
      var current = item.querySelector(".chip");
      if (current && current.textContent.trim() === stage.label) return;
      var next = chip(stage.label, stage.colour);
      if (current) current.replaceWith(next); else item.appendChild(next);
    });
  }

  window.MarketsRecon.pollJSON(root.getAttribute("data-progress-url"), POLL_MS, function (data) {
    if (data.state !== "running" || String(data.failed_documents) !== initialFailed) {
      window.location.reload();
      return false;
    }
    setText("#live-line", data.live_line);
    setText("#state-line", data.line);
    setText("#bar-label", data.bar_label);
    setText("#meta-line", data.meta);
    setText("[data-stop-calls]", formatCount(data.calls_used) + " of " + formatCount(data.call_limit) + " calls used");
    var fill = document.querySelector("#units-bar .progress__fill");
    if (fill) fill.style.width = data.percent + "%";
    if (data.counts) updateCounts(data.counts, data.units ? data.units.length : 0);
    if (data.stages) updateStages(data.stages);
    if (data.units) updateUnits(data.units);
    applyFilter();
    return true;
  });
})();
