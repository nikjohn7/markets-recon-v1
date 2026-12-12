/* Markets Recon dashboard: dialogs, copy buttons, polling, form-token fetches, clickable rows and the
   models table. No framework. */
(function () {
  "use strict";

  var tokenMeta = document.querySelector('meta[name="csrf-token"]');
  var csrfToken = tokenMeta ? tokenMeta.getAttribute("content") : "";

  /* fetch() that adds the form token header to every non-GET request. */
  function appFetch(url, options) {
    var opts = Object.assign({ credentials: "same-origin" }, options || {});
    var method = (opts.method || "GET").toUpperCase();
    var headers = new Headers(opts.headers || {});
    if (method !== "GET" && method !== "HEAD") {
      headers.set("X-CSRF-Token", csrfToken);
    }
    if (!headers.has("Accept")) {
      headers.set("Accept", "application/json");
    }
    opts.headers = headers;
    return fetch(url, opts);
  }

  /* Poll a JSON URL every intervalMs and pass each response to onData.
     onData may return false to stop polling. Returns a function that stops it. */
  function pollJSON(url, intervalMs, onData, onError) {
    var stopped = false;
    var timer = null;
    function tick() {
      if (stopped) return;
      appFetch(url)
        .then(function (response) {
          if (!response.ok) throw new Error("HTTP " + response.status);
          return response.json();
        })
        .then(function (data) {
          if (stopped) return;
          if (onData(data) === false) { stopped = true; return; }
          timer = setTimeout(tick, intervalMs);
        })
        .catch(function (error) {
          if (stopped) return;
          if (onError) onError(error);
          timer = setTimeout(tick, intervalMs);
        });
    }
    timer = setTimeout(tick, intervalMs);
    return function stop() { stopped = true; if (timer) clearTimeout(timer); };
  }

  /* Dialogs: <button data-dialog-open="ID"> opens <dialog id="ID">; [data-dialog-close] closes it.
     Focus moves to the element with [autofocus], else the first field, else the first button. */
  var openers = new WeakMap();

  function firstFocusable(dialog) {
    return dialog.querySelector("[autofocus]") ||
      dialog.querySelector("input:not([type=hidden]):not([disabled]), select:not([disabled]), textarea:not([disabled])") ||
      dialog.querySelector("button:not([disabled]), a[href]");
  }

  function openDialog(id, opener) {
    var dialog = document.getElementById(id);
    if (!dialog || typeof dialog.showModal !== "function") return;
    openers.set(dialog, opener || document.activeElement);
    dialog.showModal();
    var target = firstFocusable(dialog);
    if (target) target.focus();
  }

  function closeDialog(dialog) {
    if (dialog && dialog.open) dialog.close();
  }

  document.addEventListener("click", function (event) {
    var opener = event.target.closest("[data-dialog-open]");
    if (opener) {
      event.preventDefault();
      openDialog(opener.getAttribute("data-dialog-open"), opener);
      return;
    }
    var closer = event.target.closest("[data-dialog-close]");
    if (closer) {
      event.preventDefault();
      closeDialog(closer.closest("dialog"));
      return;
    }
    var copier = event.target.closest("[data-copy]");
    if (copier) {
      event.preventDefault();
      copyText(copier.getAttribute("data-copy"), copier);
    }
  });

  /* Return focus to the opener when a dialog closes (Escape included). */
  document.addEventListener("close", function (event) {
    var dialog = event.target;
    if (!(dialog instanceof HTMLDialogElement)) return;
    var opener = openers.get(dialog);
    if (opener && typeof opener.focus === "function") opener.focus();
  }, true);

  /* Open a dialog on load when the page asks for it (e.g. after a refused submit). */
  document.querySelectorAll("dialog[data-open-on-load]").forEach(function (dialog) {
    openDialog(dialog.id, null);
  });

  /* Copy to clipboard; the button's [data-copy-label] reads "Copied" for two seconds. */
  function copyText(text, button) {
    function done() {
      var label = button && button.querySelector("[data-copy-label]");
      if (!label) return;
      var original = label.textContent;
      label.textContent = "Copied";
      setTimeout(function () { label.textContent = original; }, 2000);
    }
    if (navigator.clipboard && window.isSecureContext) {
      navigator.clipboard.writeText(text).then(done, function () { fallbackCopy(text); done(); });
    } else {
      fallbackCopy(text);
      done();
    }
  }

  function fallbackCopy(text) {
    var area = document.createElement("textarea");
    area.value = text;
    area.setAttribute("readonly", "");
    area.className = "sr-only";
    document.body.appendChild(area);
    area.select();
    try { document.execCommand("copy"); } catch (error) { /* nothing more to try */ }
    document.body.removeChild(area);
  }

  /* Disable a form's submit buttons after the first submit, so one click makes one request. */
  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (form.hasAttribute("data-allow-resubmit")) return;
    if (form.dataset.submitted === "true") { event.preventDefault(); return; }
    form.dataset.submitted = "true";
  });
  window.addEventListener("pageshow", function () {
    document.querySelectorAll("form[data-submitted]").forEach(function (form) {
      delete form.dataset.submitted;
    });
  });

  /* Clickable rows: a <tr data-href> opens its item from a click anywhere in the row, except on a
     control inside it, and from Enter or Space while the row has focus. Ctrl or Cmd opens a new tab. */
  var ROW_CONTROLS = "a, button, input, select, textarea, label, summary";

  function openRow(row, newTab) {
    var href = row.getAttribute("data-href");
    if (!href) return;
    if (newTab) window.open(href, "_blank", "noopener");
    else window.location.assign(href);
  }

  document.addEventListener("click", function (event) {
    if (event.defaultPrevented || event.button !== 0) return;
    var row = event.target.closest && event.target.closest("tr[data-href]");
    if (!row) return;
    var control = event.target.closest(ROW_CONTROLS);
    if (control && row.contains(control)) return;
    if (window.getSelection && String(window.getSelection())) return;  /* the user is selecting text */
    openRow(row, event.ctrlKey || event.metaKey);
  });

  document.addEventListener("keydown", function (event) {
    if (event.key !== "Enter" && event.key !== " ") return;
    var row = event.target;
    if (!(row instanceof HTMLTableRowElement) || !row.hasAttribute("data-href")) return;
    event.preventDefault();
    openRow(row, event.ctrlKey || event.metaKey);
  });

  /* Models table (_macros.models_section). The wrapper's data-models JSON holds:
       lists[family][mode]   [[value, label], ...] models offered for a family and access mode
       efforts[family]       [[value, label], ...]
       presets[preset][stage]   {family, model, effort} for Recommended settings, All Claude, All GPT
       families[stage][family]  the choice a step gets when it moves to that family
       subscription_only     stages that always use the subscription lists
       other                 the model value that means "Other (type a model name)"
     The preset buttons, family selects and access choices change the table in place. Without
     JavaScript the buttons submit and the server applies the same rules. */
  function setupModels(root) {
    var data;
    try {
      data = JSON.parse(root.getAttribute("data-models"));
    } catch (error) {
      return;
    }
    var OTHER = data.other;
    var subscriptionOnly = data.subscription_only || [];
    var rows = Array.prototype.slice.call(root.querySelectorAll("tr[data-stage]"));
    var differsNote = root.querySelector("[data-differs]");
    var differsText = differsNote ? decodeURIComponent(differsNote.getAttribute("data-differs-line") || "") : "";

    function part(row, role) { return row.querySelector('[data-role="' + role + '"]'); }
    function stageOf(row) { return row.getAttribute("data-stage"); }
    function fixed(row) { return subscriptionOnly.indexOf(stageOf(row)) >= 0; }

    function accessMode(family) {
      var mode = "subscription";
      root.querySelectorAll('input[type="radio"][name="' + family + '_access"]').forEach(function (radio) {
        if (radio.checked) mode = radio.value;
      });
      return mode;
    }

    function listed(items, value) {
      return items.some(function (item) { return item[0] === value; });
    }

    function fill(select, items, value) {
      select.textContent = "";
      items.forEach(function (item) {
        var option = document.createElement("option");
        option.value = item[0];
        option.textContent = item[1];
        select.appendChild(option);
      });
      select.value = value;
      if (select.value !== value && select.options.length) select.selectedIndex = 0;
    }

    /* The typed model name shows, and is required, only while Other is chosen. */
    function showOther(row) {
      var other = part(row, "other");
      if (!other) return;
      var on = part(row, "model").value === OTHER;
      other.hidden = !on;
      other.required = on;
    }

    /* The row's choice as the server would read it; a typed model name stands for Other. */
    function current(row) {
      var model = part(row, "model").value;
      var other = part(row, "other");
      return {
        family: part(row, "family").value,
        model: model === OTHER ? (other ? other.value.trim() : "") : model,
        effort: part(row, "effort").value
      };
    }

    /* Set a row to {family, model, effort}, rebuilding its lists for the family and access mode.
       A model the list lacks is kept as a typed name where the list offers Other (GPT by API);
       otherwise the step gets its default model for the family. */
    function setRow(row, choice) {
      var stage = stageOf(row);
      var family = choice.family;
      var mode = fixed(row) ? "subscription" : accessMode(family);
      var items = (data.lists[family] || {})[mode] || [];
      var fallback = data.families[stage][family];
      var typed = family === "gpt" && mode === "api";
      var options = typed ? items.concat([[OTHER, "Other (type a model name)"]]) : items;
      var modelSelect = part(row, "model");
      var other = part(row, "other");
      part(row, "family").value = family;
      part(row, "shown").value = family;
      if (listed(items, choice.model)) {
        fill(modelSelect, options, choice.model);
      } else if (typed && choice.model) {
        fill(modelSelect, options, OTHER);
        if (other) other.value = choice.model;
      } else {
        fill(modelSelect, options, fallback.model);
      }
      if (other && modelSelect.value !== OTHER) other.value = "";
      showOther(row);
      var efforts = data.efforts[family] || [];
      fill(part(row, "effort"), efforts, listed(efforts, choice.effort) ? choice.effort : fallback.effort);
    }

    /* Access choices show only for the families the steps use; the GPT API address only for GPT by API. */
    function updateAccess() {
      var used = {};
      rows.forEach(function (row) {
        if (!fixed(row)) used[part(row, "family").value] = true;
      });
      root.querySelectorAll("[data-access-row]").forEach(function (line) {
        line.hidden = !used[line.getAttribute("data-access-row")];
      });
      var address = root.querySelector("[data-gpt-address]");
      if (address) address.hidden = !(used.gpt && accessMode("gpt") === "api");
    }

    function updateDiffers() {
      if (!differsNote) return;
      var recommended = data.presets.recommended || {};
      var differs = rows.some(function (row) {
        var want = recommended[stageOf(row)];
        var have = current(row);
        return !want || want.family !== have.family || want.model !== have.model || want.effort !== have.effort;
      });
      differsNote.textContent = differs ? differsText : "";
      differsNote.hidden = !differs;
    }

    function refresh() {
      updateAccess();
      updateDiffers();
    }

    root.addEventListener("click", function (event) {
      var button = event.target.closest("[data-preset]");
      if (!button) return;
      var preset = data.presets[button.getAttribute("data-preset")];
      if (!preset) return;
      event.preventDefault();
      rows.forEach(function (row) {
        var choice = preset[stageOf(row)];
        if (choice) setRow(row, choice);
      });
      refresh();
    });

    root.addEventListener("change", function (event) {
      var target = event.target;
      var row = target.closest("tr[data-stage]");
      var role = target.getAttribute("data-role");
      if (row && role === "family") {
        setRow(row, data.families[stageOf(row)][target.value]);
      } else if (row && role === "model") {
        showOther(row);
        if (target.value === OTHER && part(row, "other")) part(row, "other").focus();
      } else if (target.type === "radio" && /_access$/.test(target.name)) {
        var family = target.name.replace(/_access$/, "");
        rows.forEach(function (each) {
          if (!fixed(each) && part(each, "family").value === family) setRow(each, current(each));
        });
      }
      refresh();
    });

    root.addEventListener("input", function (event) {
      if (event.target.getAttribute("data-role") === "other") updateDiffers();
    });

    rows.forEach(showOther);
    updateAccess();
  }

  document.querySelectorAll("[data-models]").forEach(setupModels);

  var lastUsageHtml;
  function updateUsage(html) {
    if (!html || html === lastUsageHtml) return;
    lastUsageHtml = html;
    var template = document.createElement("template");
    template.innerHTML = html;
    // Keep the disclosure open and preserve its focus while its contents update.
    ["[data-usage-totals]", "[data-usage-breakdown]"].forEach(function (selector) {
      var target = document.querySelector(selector);
      var next = template.content.querySelector(selector);
      if (target && next && target.innerHTML !== next.innerHTML) {
        target.replaceChildren(...next.childNodes);
      }
    });
  }

  window.MarketsRecon = {
    csrfToken: csrfToken,
    fetch: appFetch,
    pollJSON: pollJSON,
    openDialog: openDialog,
    closeDialog: closeDialog,
    copyText: copyText,
    updateUsage: updateUsage
  };
})();
