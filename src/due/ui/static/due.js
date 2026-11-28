// DUE local UI · by Abhishek Manjunatha. Loaded before Alpine and htmx; no inline scripts (strict CSP).
(function () {
  "use strict";

  // File pickers fill a textarea (HAR / Postman / OpenAPI imports): nothing is uploaded elsewhere.
  document.addEventListener("change", function (ev) {
    var input = ev.target;
    if (!input.matches || !input.matches("input[type=file][data-fill]")) return;
    var file = input.files && input.files[0];
    var target = document.querySelector(input.getAttribute("data-fill"));
    if (!file || !target) return;
    file.text().then(function (text) { target.value = text; });
  });

  // Live run page (UI_WIREFRAMES §10): server-sent events from /jobs/<id>/events.
  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function startJob(root) {
    var url = root.getAttribute("data-events");
    var log = root.querySelector(".events");
    var units = root.querySelector("tbody.units");
    var state = root.querySelector("[data-job-state]");
    var rows = {};
    var source = new EventSource(url);

    function unitRow(ev) {
      var key = [ev.source, ev.stream, ev.partition || "", ev.window || ""].join("|");
      if (!rows[key]) {
        var tr = el("tr");
        tr.appendChild(el("td", "mono", ev.source + "." + ev.stream));
        tr.appendChild(el("td", "mono", ev.partition || "-"));
        tr.appendChild(el("td", "mono", ev.window || "-"));
        var bar = el("td"); var p = el("div", "progress"); p.appendChild(el("i")); bar.appendChild(p);
        tr.appendChild(bar);
        tr.appendChild(el("td", "num", "0"));
        tr.appendChild(el("td", "num", "0"));
        tr.appendChild(el("td", "status running", "running"));
        units.appendChild(tr);
        rows[key] = tr;
      }
      return rows[key];
    }

    source.onmessage = function (msg) {
      var ev = JSON.parse(msg.data);
      var line = ev.at + "  " + ev.event;
      if (ev.source) line += "  " + ev.source + "." + ev.stream + (ev.partition ? " [" + ev.partition + "]" : "");
      if (ev.pages !== undefined) line += "  page " + ev.pages + " · " + ev.records + " record(s)";
      if (ev.status) line += "  " + ev.status;
      if (ev.error) line += "  " + ev.error;
      log.appendChild(el("div", null, line));
      log.scrollTop = log.scrollHeight;
      if (ev.event === "unit.started" || ev.event === "page") {
        var row = unitRow(ev);
        if (ev.pages !== undefined) {
          row.children[4].textContent = ev.pages;
          row.children[5].textContent = ev.records;
        }
      }
      if (ev.event === "unit.finished") {
        var done = unitRow(ev);
        var counts = ev.counts || {};
        if (counts.pages !== undefined) done.children[4].textContent = counts.pages;
        if (counts.written !== undefined) done.children[5].textContent = counts.written;
        done.children[6].textContent = ev.status;
        done.children[6].className = "status " + ev.status;
        done.children[3].firstChild.className = "progress " + (ev.status === "committed" ? "done" : "bad");
      }
      if (ev.event === "run.started" && ev.run_id) {
        root.querySelectorAll("[data-run-link]").forEach(function (a) {
          a.href = "/runs/" + ev.run_id; a.hidden = false;
        });
      }
      if (ev.event === "job.done") {
        source.close();
        var ok = ev.exit_code === 0;
        state.textContent = ok ? "finished" : "finished with exit code " + ev.exit_code;
        state.className = "status " + (ok ? "ok" : "fail");
        if (ev.error) log.appendChild(el("div", "status fail", ev.error));
      }
    };
    source.onerror = function () {
      if (state.textContent === "running") state.textContent = "connection lost; reload to see the outcome";
    };
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("[data-events]").forEach(startJob);
  });
})();
