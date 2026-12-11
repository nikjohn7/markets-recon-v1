/* Results and document pages: filter selects apply on change; a document scrolls to its cited passage. */
(function () {
  "use strict";

  document.querySelectorAll("form[data-results-filters] select").forEach(function (select) {
    select.addEventListener("change", function () {
      if (select.form) select.form.submit();
    });
  });

  var mark = document.getElementById("evidence");
  if (mark && typeof mark.scrollIntoView === "function") {
    mark.scrollIntoView({ block: "center" });
  }
})();
