/* Trial area: upload a document, call POST /v1/demo/extract, draw the result.
   All server-provided text is inserted with textContent, never as HTML. */
(function () {
  "use strict";
  var UI = window.SIMAN_UI || {};
  var T = UI.try || {};
  var CFG = Object.assign({ apiBase: "", docsUrl: "" }, window.SIMAN_CONFIG || {});
  var IS_HE = UI.lang === "he";
  var MAX_BYTES = 5 * 1024 * 1024;
  var OK_NAME = /\.(png|jpe?g|pdf)$/i;
  var $ = function (id) { return document.getElementById(id); };

  var form = $("try-form"), drop = $("drop"), input = $("file"), dropFile = $("drop-file");
  var analyze = $("analyze"), sample = $("sample"), docType = $("doc_type");
  var progressEl = $("progress"), barEl = $("progress-bar"), fillEl = $("progress-fill"), pctEl = $("progress-pct"), stageEl = $("progress-stage"), etaEl = $("progress-eta"), statusEl = $("status"), errorEl = $("error"), resultEl = $("result");
  var current = null, objectUrl = null, lastJson = "";

  function el(tag, attrs, kids) {
    var n = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === "text") n.textContent = attrs[k]; else n.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) { if (c) n.appendChild(c); });
    return n;
  }
  function icon(id) {
    var s = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    s.setAttribute("aria-hidden", "true");
    var u = document.createElementNS("http://www.w3.org/2000/svg", "use");
    u.setAttribute("href", "#" + id);
    s.appendChild(u);
    return s;
  }
  function show(n, on) { n.hidden = !on; }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }

  // docs link
  if (CFG.docsUrl) { $("docs-a").setAttribute("href", CFG.docsUrl); show($("docs-link"), true); }

  /* ---------- file selection ---------- */
  function fail(msg) { errorEl.textContent = msg; show(errorEl, true); show(statusEl, false); }
  function setFile(f) {
    show(errorEl, false);
    if (!f) return;
    if (!OK_NAME.test(f.name)) return fail(T.err_type);
    if (f.size > MAX_BYTES) return fail(T.err_size);
    current = f;
    dropFile.textContent = T.file_chosen + " " + f.name;
    show(dropFile, true);
    analyze.disabled = false;
  }
  input.addEventListener("change", function () { setFile(input.files[0]); });
  drop.addEventListener("click", function (e) { if (e.target.tagName !== "LABEL" && e.target.tagName !== "INPUT") input.click(); });
  drop.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); input.click(); } });
  ["dragenter", "dragover"].forEach(function (ev) {
    drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.add("over"); });
  });
  ["dragleave", "drop"].forEach(function (ev) {
    drop.addEventListener(ev, function (e) { e.preventDefault(); drop.classList.remove("over"); });
  });
  drop.addEventListener("drop", function (e) { setFile(e.dataTransfer.files[0]); });

  sample.addEventListener("click", function () {
    fetch(UI.base + "assets/sample-invoice.png").then(function (r) { return r.blob(); }).then(function (b) {
      docType.value = "invoice";
      setFile(new File([b], "sample-invoice.png", { type: "image/png" }));
      run();
    }).catch(function () { fail(T.err_net); });
  });
  form.addEventListener("submit", function (e) { e.preventDefault(); run(); });
  // wake the model server (it scales to zero when hosted) while the visitor is still choosing a file
  try { fetch(CFG.apiBase + "/v1/demo/warm", { cache: "no-store" }).catch(function () {}); } catch (e) { /* ignore */ }

  /* ---------- call the API ---------- */
  function run() {
    if (!current) return;
    show(errorEl, false); show(resultEl, false);
    show(statusEl, false);
    analyze.disabled = true; sample.disabled = true;
    var fd = new FormData();
    fd.append("file", current);
    fd.append("doc_type", docType.value);
    var type = docType.value, file = current;
    var statusKey = { 400: "err_400", 404: "err_404", 413: "err_413", 415: "err_415", 422: "err_400", 429: "err_429", 503: "err_503", 504: "err_500" };
    var done = false;
    function handle(ev) {
      if (ev.event === "progress") setProgress(ev);
      else if (ev.event === "result") { done = true; setProgress({ stage: "finish", percent: 100, eta: 0 }); render(ev.data, type, file); }
      else if (ev.event === "error") { throw new Error(statusKey[ev.status] || "err_500"); }
    }
    function parse(buf, final) {
      var parts = buf.split("\n"), rest = final ? "" : parts.pop();
      parts.forEach(function (l) { if (l.trim()) handle(JSON.parse(l)); });
      return rest;
    }
    setProgress({ stage: "prepare", percent: 0, eta: null });
    fetch(CFG.apiBase + "/v1/demo/extract-stream", { method: "POST", body: fd })
      .then(function (r) {
        if (!r.ok) throw new Error(statusKey[r.status] || "err_500");
        if (!r.body || !r.body.getReader) return r.text().then(function (t) { parse(t, true); });
        var reader = r.body.getReader(), dec = new TextDecoder(), buf = "";
        function pump() {
          return reader.read().then(function (x) {
            if (x.done) { parse(buf + dec.decode(), true); return; }
            buf = parse(buf + dec.decode(x.value, { stream: true }), false);
            return pump();
          });
        }
        return pump();
      })
      .then(function () { if (!done) throw new Error("err_net"); show(statusEl, false); show(progressEl, false); })
      .catch(function (err) {
        show(progressEl, false);
        var key = err && /^err_/.test(err.message) ? err.message : "err_net";
        fail(T[key]);
      })
      .then(function () { analyze.disabled = false; sample.disabled = false; });
  }

  function setProgress(p) {
    var pct = Math.max(0, Math.min(100, Math.round(p.percent || 0)));
    show(progressEl, true);
    barEl.setAttribute("aria-valuenow", String(pct));
    barEl.setAttribute("aria-label", T.progress_label || "");
    fillEl.style.width = pct + "%";
    pctEl.textContent = pct + "%";
    stageEl.textContent = T["st_" + p.stage] || "";
    etaEl.textContent = p.eta == null ? "" : (p.eta >= 2 ? (T.eta_sec || "").replace("{n}", Math.round(p.eta)) : (pct < 100 ? T.eta_soon : ""));
  }

  /* ---------- formatting ---------- */
  function fmtMoney(n) { return n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function fmtValue(name, f, kinds) {
    if (f.value === null || f.value === undefined) return f.raw || "";
    if (name === "document_kind") return kinds[f.value] || f.value;
    if (name === "vat_rate") return f.value + "%";
    if (typeof f.value === "number") return fmtMoney(f.value);
    if (/^\d{4}-\d{2}-\d{2}$/.test(f.value)) { var p = f.value.split("-"); return p[2] + "/" + p[1] + "/" + p[0]; }
    return String(f.value);
  }
  function label(type, name) { return ((T.labels || {})[type] || {})[name] || name; }

  /* ---------- render ---------- */
  function render(data, type, file) {
    var ex = data.extraction;
    var fields = ex.fields, flagged = {};
    ex.review_reasons.forEach(function (r) {
      (r.fields || [r.field]).forEach(function (f) { if (f) flagged[String(f).split("[")[0]] = true; });
    });
    Object.keys(fields).forEach(function (k) {
      var f = fields[k];
      if (!Array.isArray(f) && f.raw && !f.grounded) flagged[k] = true;
    });

    // verdict
    var v = $("verdict"); clear(v);
    var ok = !ex.needs_review;
    v.className = "verdict " + (ok ? "pass" : "fail");
    v.appendChild(el("span", { "class": "badge" }, [icon(ok ? "i-tick" : "i-cross"), el("span", { text: ok ? T.passed : T.review })]));
    $("secs").textContent = T.seconds + ": " + data.seconds + " " + T.seconds_unit;

    // preview with boxes
    var frame = $("doc-frame"); clear(frame);
    if (objectUrl) { URL.revokeObjectURL(objectUrl); objectUrl = null; }
    var page = data.pages[0] || {};
    var src = null;
    if (/\.pdf$/i.test(file.name)) src = page.preview; else { objectUrl = URL.createObjectURL(file); src = objectUrl; }
    if (src) {
      frame.appendChild(el("img", { src: src, alt: T.preview_alt }));
      if (page.w && page.h) {
        Object.keys(fields).forEach(function (k) {
          var f = fields[k], ev = !Array.isArray(f) && f.evidence;
          if (!ev || !ev.bbox || ev.page !== 1) return;
          var b = ev.bbox;
          var box = el("div", { "class": "box" + (flagged[k] ? " bad" : ""), "data-f": k });
          box.style.left = (b[0] / page.w * 100) + "%";
          box.style.top = (b[1] / page.h * 100) + "%";
          box.style.width = ((b[2] - b[0]) / page.w * 100) + "%";
          box.style.height = ((b[3] - b[1]) / page.h * 100) + "%";
          frame.appendChild(box);
        });
      }
    }
    var note = $("page-note");
    if (data.pages.length > 1) { note.textContent = T.page_note + " " + data.pages.length; show(note, true); } else show(note, false);

    // fields table
    var tbl = $("fields"); clear(tbl);
    Object.keys(fields).forEach(function (k) {
      var f = fields[k];
      if (Array.isArray(f)) return;
      var missingReq = ex.review_reasons.some(function (r) { return r.code === "missing_required" && r.field === k; });
      if (!f.raw && !missingReq) return;
      var bad = !!flagged[k];
      var st;
      if (!f.raw) st = el("span", { "class": "st bad" }, [icon("i-cross"), el("span", { text: T.missing })]);
      else if (bad) st = el("span", { "class": "st bad" }, [icon("i-cross"), el("span", { text: T.check })]);
      else if (f.corrected) st = el("span", { "class": "st ok" }, [icon("i-tick"), el("span", { text: T.corrected })]);
      else st = el("span", { "class": "st ok" }, [icon("i-tick"), el("span", { text: T.found })]);
      var val = el("bdi", { text: f.raw ? fmtValue(k, f, T.kinds || {}) : "" });
      var tr = el("tr", { "data-f": k, "class": bad ? "bad" : "" }, [
        el("th", { scope: "row", text: label(type, k) }), el("td", {}, [val]), el("td", {}, [st])
      ]);
      tbl.appendChild(tr);
    });
    // hover link between rows and boxes
    function hot(k, on) {
      document.querySelectorAll('[data-f="' + k + '"]').forEach(function (n) { n.classList.toggle("hot", on); });
    }
    document.querySelectorAll("#fields tr, #doc-frame .box").forEach(function (n) {
      var k = n.getAttribute("data-f");
      n.addEventListener("mouseenter", function () { hot(k, true); });
      n.addEventListener("mouseleave", function () { hot(k, false); });
    });

    // line items
    var rows = (ex.values.line_items || []);
    var items = $("items"); clear(items);
    if (rows.length) {
      var head = el("tr", {}, [T.desc, T.qty, T.price, T.line_total].map(function (h) { return el("th", { scope: "col", text: h }); }));
      items.appendChild(el("thead", {}, [head]));
      var body = el("tbody");
      var rawRows = ex.fields.line_items || [];
      rows.forEach(function (r, i) {
        var rf = rawRows[i] || {};
        function fx(c) { return rf[c] && rf[c].corrected ? "fixed" : ""; }
        body.appendChild(el("tr", {}, [
          el("td", { text: r.description == null ? "" : r.description }),
          el("td", { "class": fx("quantity"), text: r.quantity == null ? "" : String(r.quantity) }),
          el("td", { "class": fx("unit_price"), text: r.unit_price == null ? "" : fmtMoney(r.unit_price) }),
          el("td", { "class": fx("total"), text: r.total == null ? "" : fmtMoney(r.total) })
        ]));
      });
      items.appendChild(body);
    }
    show($("items-wrap"), rows.length > 0);

    // payment rows (receipts)
    var pays = ex.values.payments || [], pay = $("pay"); clear(pay);
    if (pays.length) {
      pay.appendChild(el("thead", {}, [el("tr", {}, [T.pay_method, T.pay_voucher, T.pay_due, T.pay_amount].map(function (h) { return el("th", { scope: "col", text: h }); }))]));
      var pb = el("tbody");
      pays.forEach(function (r) {
        pb.appendChild(el("tr", {}, [
          el("td", { text: r.method == null ? "" : r.method }),
          el("td", { text: r.voucher_no == null ? "" : r.voucher_no }),
          el("td", { text: r.due_date ? fmtValue("d", { value: r.due_date }, {}) : "" }),
          el("td", { text: r.amount == null ? "" : fmtMoney(r.amount) })
        ]));
      });
      pay.appendChild(pb);
    }
    show($("pay-wrap"), pays.length > 0);

    // payslip: pay components and deductions
    function simpleTable(id, wrapId, rows, cols) {
      var t = $(id); clear(t);
      if (rows.length) {
        t.appendChild(el("thead", {}, [el("tr", {}, cols.map(function (c) { return el("th", { scope: "col", text: c[0] }); }))]));
        var b = el("tbody");
        rows.forEach(function (r) {
          b.appendChild(el("tr", {}, cols.map(function (c) { return el("td", { text: r[c[1]] == null ? "" : (c[2] ? c[2](r[c[1]]) : String(r[c[1]])) }); })));
        });
        t.appendChild(b);
      }
      show($(wrapId), rows.length > 0);
    }
    simpleTable("earn", "earn-wrap", ex.values.earnings || [], [[T.col_desc, "description"], [T.col_qty, "quantity"], [T.col_rate, "rate", fmtMoney], [T.pay_amount, "amount", fmtMoney]]);
    simpleTable("ded", "ded-wrap", ex.values.deductions || [], [[T.col_desc, "description"], [T.col_kind, "kind", function (k) { return (T.ded_kinds || {})[k] || k; }], [T.pay_amount, "amount", fmtMoney]]);

    // payslip: what the employee costs the employer
    (function () {
      var c = ex.employer_cost, rows = [], C = T.cost || {};
      if (c && c.status === "ok" || c && c.status === "unverified") {
        var add = function (k, v, note) { if (v != null) rows.push({ item: C[k] || k, amount: v, note: note || "" }); };
        add("gross", ex.values.gross_salary);
        add("employer_ni", c.employer_national_insurance.amount, C.employer_ni_note);
        add("employer_pension", c.employer_pension);
        add("employer_severance", c.employer_severance);
        add("employer_study_fund", c.employer_study_fund, C.study_note);
        add("total", c.total_employer_cost);
        add("to_tax_authority", c.remittances.tax_authority_income_tax_withheld, C.tax_note);
        add("to_ni_institute", c.remittances.national_insurance_institute, C.ni_note);
        add("to_funds", c.remittances.pension_and_study_funds);
      }
      simpleTable("cost", "cost-wrap", rows, [[T.col_desc, "item"], [T.pay_amount, "amount", fmtMoney], [T.col_note, "note"]]);
      var note = $("cost-note"); clear(note);
      if (c && c.status === "unverified") note.textContent = C.unverified;
      else if (c && c.status === "no_rates_for_period") { note.textContent = C.no_rates; show($("cost-wrap"), true); }
      else if (c && c.status === "ok") note.textContent = (C.verified || "").replace("{d}", c.verified_on);
    })();

    // reasons + checks
    function ruleText(rule, fieldsOfIssue) {
      var issue = ex.validation.issues.filter(function (i) { return i.rule === rule && (!fieldsOfIssue || i.fields.join() === fieldsOfIssue.join()); })[0];
      return IS_HE && issue ? issue.message : (T.rule[rule] || rule);
    }
    var why = $("why"); clear(why);
    ex.review_reasons.forEach(function (r) {
      var txt;
      if (r.code === "validation_failed") txt = T.reason.validation_failed.replace("{r}", ruleText(r.rule, r.fields));
      else txt = (T.reason[r.code] || r.code).replace("{f}", label(type, String(r.field).split("[")[0]) + (String(r.field).indexOf("[") > -1 ? " (" + T.items + ")" : ""));
      why.appendChild(el("li", { text: txt }));
    });
    show($("why-wrap"), ex.review_reasons.length > 0);

    var checks = $("checks"); clear(checks);
    var nfix = (ex.corrections || []).length;
    if (nfix) checks.appendChild(el("li", { "class": "pass", text: T.corrected_note.replace("{n}", String(nfix)) }));
    var warnings = ex.validation.issues.filter(function (i) { return i.severity !== "error"; });
    warnings.forEach(function (i) {
      checks.appendChild(el("li", { "class": "warn", text: IS_HE ? i.message : (T.rule[i.rule] || i.rule) }));
    });
    show($("checks-wrap"), warnings.length > 0);

    // json
    lastJson = JSON.stringify({ extraction: ex }, null, 2);
    $("json").textContent = lastJson;
    show($("json"), false);
    $("json-toggle").textContent = T.show_json;
    $("json-toggle").setAttribute("aria-expanded", "false");

    show(resultEl, true);
    resultEl.scrollIntoView({ behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "start" });
  }

  $("json-toggle").addEventListener("click", function () {
    var open = $("json").hidden;
    show($("json"), open);
    this.textContent = open ? T.hide_json : T.show_json;
    this.setAttribute("aria-expanded", String(open));
  });
  $("json-copy").addEventListener("click", function () {
    var b = this;
    function done() { var old = b.textContent; b.textContent = T.copied; setTimeout(function () { b.textContent = old; }, 1500); }
    if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(lastJson).then(done);
    else { var ta = el("textarea"); ta.value = lastJson; document.body.appendChild(ta); ta.select(); document.execCommand("copy"); ta.remove(); done(); }
  });
})();
