/* New batch, Check your batch and group notes pages: the chosen-files line, folder choice and drops
   (folders included), upload on choice where the form asks for it, long document tables, and reload
   while the documents are grouped. */
(function () {
  "use strict";

  function plural(count, word) {
    return count.toLocaleString() + " " + word + (count === 1 ? "" : "s");
  }

  /* A name starting with "." in any folder of the path (for example .DS_Store) is never sent. */
  function hiddenPath(path) {
    return String(path || "").split("/").some(function (part) { return part.charAt(0) === "."; });
  }

  function chosenFiles(form) {
    var files = [];
    form.querySelectorAll('input[type="file"]').forEach(function (input) {
      Array.prototype.forEach.call(input.files || [], function (file) { files.push(file); });
    });
    return files;
  }

  function summarize(form) {
    var summary = form && form.querySelector("[data-file-summary]");
    if (!summary) return;
    var files = chosenFiles(form);
    if (!files.length) {
      summary.textContent = "No files chosen.";
      return;
    }
    var text = plural(files.length, "file") + " chosen";
    if (form.querySelector("[data-files]")) {
      var csv = files.filter(function (file) { return /\.csv$/i.test(file.name); }).length;
      var zip = files.filter(function (file) { return /\.zip$/i.test(file.name); }).length;
      if (csv) text += ", including " + plural(csv, "CSV");
      else if (zip) text += ", including " + plural(zip, "zip file");
      else text += ". No CSV among them yet";
    }
    summary.textContent = text + ".";
  }

  function submitUploads(form) {
    if (!form || !form.hasAttribute("data-auto-submit") || !chosenFiles(form).length) return;
    if (typeof form.requestSubmit === "function") form.requestSubmit();
    else form.submit();
  }

  /* Put a list of File objects into a file input; false when the browser does not allow it. */
  function setFiles(input, files) {
    if (typeof DataTransfer !== "function") return false;
    try {
      var transfer = new DataTransfer();
      files.forEach(function (file) { transfer.items.add(file); });
      input.files = transfer.files;
      return true;
    } catch (error) {
      return false;
    }
  }

  /* Every file under a dropped entry, folders read recursively; hidden names are skipped. */
  function readEntry(entry) {
    if (!entry || entry.name.charAt(0) === ".") return Promise.resolve([]);
    if (entry.isFile) {
      return new Promise(function (resolve) {
        entry.file(function (file) { resolve([file]); }, function () { resolve([]); });
      });
    }
    if (!entry.isDirectory) return Promise.resolve([]);
    var reader = entry.createReader();
    var entries = [];
    return new Promise(function (resolve) {
      function next() {
        reader.readEntries(function (batch) {
          if (!batch.length) { resolve(entries); return; }
          entries = entries.concat(Array.prototype.slice.call(batch));
          next();
        }, function () { resolve(entries); });
      }
      next();
    }).then(function (children) {
      return Promise.all(children.map(function (child) { return readEntry(child); }));
    }).then(function (lists) {
      return lists.reduce(function (all, list) { return all.concat(list); }, []);
    });
  }

  function droppedFiles(transfer) {
    var items = transfer.items ? Array.prototype.slice.call(transfer.items) : [];
    /* Read the entries now: the drop's items are emptied once the event ends. */
    var entries = items
      .filter(function (item) { return item.kind === "file" && typeof item.webkitGetAsEntry === "function"; })
      .map(function (item) { return item.webkitGetAsEntry(); })
      .filter(Boolean);
    if (!entries.length) {
      return Promise.resolve(Array.prototype.filter.call(transfer.files || [], function (file) {
        return !hiddenPath(file.name);
      }));
    }
    return Promise.all(entries.map(function (entry) { return readEntry(entry); })).then(function (lists) {
      return lists.reduce(function (all, list) { return all.concat(list); }, []);
    });
  }

  /* File inputs: a chosen folder drops its hidden files; the line under the drop zone shows what
     was chosen; forms marked data-auto-submit upload at once. */
  document.querySelectorAll('form input[type="file"]').forEach(function (input) {
    input.addEventListener("change", function () {
      if (input.hasAttribute("data-folder") && input.files && input.files.length) {
        var all = Array.prototype.slice.call(input.files);
        var kept = all.filter(function (file) { return !hiddenPath(file.webkitRelativePath || file.name); });
        if (kept.length !== all.length) setFiles(input, kept);
      }
      summarize(input.form);
      submitUploads(input.form);
    });
  });

  /* Drop zones: dropped files and folders go into the zone's file input. */
  document.querySelectorAll("[data-dropzone]").forEach(function (zone) {
    var input = zone.querySelector("input[data-files]") || zone.querySelector('input[type="file"]');
    var folder = zone.querySelector("input[data-folder]");
    if (!input) return;
    ["dragenter", "dragover"].forEach(function (name) {
      zone.addEventListener(name, function (event) {
        event.preventDefault();
        zone.classList.add("dropzone--active");
      });
    });
    zone.addEventListener("dragleave", function (event) {
      if (!zone.contains(event.relatedTarget)) zone.classList.remove("dropzone--active");
    });
    zone.addEventListener("drop", function (event) {
      event.preventDefault();
      zone.classList.remove("dropzone--active");
      if (!event.dataTransfer) return;
      droppedFiles(event.dataTransfer).then(function (files) {
        if (!files.length || !setFiles(input, files)) return;
        if (folder) folder.value = "";
        summarize(input.form);
        submitUploads(input.form);
      });
    });
  });

  /* Long document tables: show the first rows, with a toggle for the rest. */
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

  /* While the documents are grouped, reload the page every few seconds. */
  var waiting = document.querySelector("[data-reload-after]");
  if (waiting) {
    var seconds = parseInt(waiting.getAttribute("data-reload-after"), 10) || 5;
    setTimeout(function () { window.location.reload(); }, seconds * 1000);
  }
})();
