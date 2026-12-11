/* Markets Recon dashboard: dialogs, copy buttons, polling and form-token fetches. No framework. */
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

  /* Model choices: a changed profile, family or access choice submits Update models,
     so each step lists its family's models. Without JavaScript, the button does the same. */
  document.querySelectorAll("[data-model-auto]").forEach(function (input) {
    input.addEventListener("change", function () {
      var form = input.form;
      var button = form && document.querySelector('[data-model-update][form="' + form.id + '"]');
      if (!button && form) button = form.querySelector("[data-model-update]");
      if (!button || typeof form.requestSubmit !== "function") return;
      form.requestSubmit(button);
    });
  });

  window.MarketsRecon = {
    csrfToken: csrfToken,
    fetch: appFetch,
    pollJSON: pollJSON,
    openDialog: openDialog,
    closeDialog: closeDialog,
    copyText: copyText
  };
})();
