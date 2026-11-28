// 画面:data/status.json(今の在庫)と、changes.csv・alerts.csv(履歴)を読み込んで表示する
(function () {
  "use strict";

  var CHANGES_SHOWN = 20;
  var NOTE_OK = "そろっています";
  var NOTE_OUT = "在庫切れ";

  var state = { status: null, filter: "all" };

  function parseCsv(text) {
    var rows = [];
    var row = [];
    var field = "";
    var quoted = false;
    for (var i = 0; i < text.length; i++) {
      var c = text[i];
      if (quoted) {
        if (c === '"' && text[i + 1] === '"') { field += '"'; i++; }
        else if (c === '"') { quoted = false; }
        else { field += c; }
      } else if (c === '"') {
        quoted = true;
      } else if (c === ",") {
        row.push(field); field = "";
      } else if (c === "\n" || c === "\r") {
        if (c === "\r" && text[i + 1] === "\n") i++;
        row.push(field); field = "";
        if (row.length > 1 || row[0] !== "") rows.push(row);
        row = [];
      } else {
        field += c;
      }
    }
    if (field !== "" || row.length) { row.push(field); rows.push(row); }
    return rows;
  }

  function toObjects(text) {
    var rows = parseCsv(text.replace(/^﻿/, ""));
    var head = rows.shift() || [];
    return rows.map(function (r) {
      var item = {};
      head.forEach(function (name, i) { item[name] = r[i] || ""; });
      return item;
    });
  }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function shortStamp(stamp) {
    var p = stamp.split(/[- :]/);
    return p.length >= 5 ? Number(p[1]) + "/" + Number(p[2]) + " " + p[3] + ":" + p[4] : stamp;
  }

  function badgeClass(note) {
    if (note === NOTE_OK) return "badge-ok";
    if (note === NOTE_OUT) return "badge-out";
    return "badge-warn";
  }

  function productCell(name, sku) {
    var td = document.createElement("td");
    td.appendChild(el("div", "product", name));
    td.appendChild(el("div", "sku", sku));
    return td;
  }

  function matchesFilter(item) {
    if (state.filter === "attention") return item.note !== NOTE_OK && item.note !== NOTE_OUT;
    if (state.filter === "out") return item.shared === 0;
    return true;
  }

  function renderStock() {
    var status = state.status;
    var head = document.getElementById("stock-head");
    var body = document.getElementById("stock-body");
    head.textContent = "";
    body.textContent = "";

    var th = el("th", "", "商品");
    th.scope = "col";
    head.appendChild(th);
    status.stores.forEach(function (store) {
      var cell = el("th", "num", store.name);
      cell.scope = "col";
      head.appendChild(cell);
    });
    [["共有在庫", "num"], ["状態", ""]].forEach(function (column) {
      var cell = el("th", column[1], column[0]);
      cell.scope = "col";
      head.appendChild(cell);
    });

    var shown = status.skus.filter(matchesFilter);
    shown.forEach(function (item) {
      var tr = document.createElement("tr");
      tr.appendChild(productCell(item.name, item.sku));
      status.stores.forEach(function (store) {
        var quantity = item.quantities[store.id];
        var td = el("td", "num");
        td.setAttribute("data-label", store.name);
        if (quantity === null || quantity === undefined) {
          td.appendChild(el("span", "missing", "未登録"));
        } else {
          var differs = item.shared !== null && quantity !== item.shared;
          td.appendChild(el("span", differs ? "diff" : "", quantity.toLocaleString("ja-JP")));
        }
        tr.appendChild(td);
      });
      var shared = el("td", "num shared", item.shared === null ? "–" : item.shared.toLocaleString("ja-JP"));
      shared.setAttribute("data-label", "共有在庫");
      tr.appendChild(shared);
      var note = el("td", "nowrap");
      note.setAttribute("data-label", "状態");
      note.appendChild(el("span", "badge " + badgeClass(item.note), item.note));
      tr.appendChild(note);
      body.appendChild(tr);
    });
    document.getElementById("stock-empty").hidden = shown.length > 0;
    document.querySelector("#stock-title").closest("section").querySelector(".table-wrap").hidden = shown.length === 0;
  }

  function renderAlerts(alerts) {
    var body = document.getElementById("alerts-body");
    alerts.slice().reverse().slice(0, CHANGES_SHOWN).forEach(function (alert) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "nowrap", shortStamp(alert["日時"])));
      var kind = el("td", "nowrap");
      kind.appendChild(el("span", "badge badge-warn", alert["種類"]));
      tr.appendChild(kind);
      tr.appendChild(productCell(alert["商品名"], alert["SKU"]));
      tr.appendChild(el("td", "", alert["内容"]));
      body.appendChild(tr);
    });
    document.getElementById("alerts-wrap").hidden = alerts.length === 0;
    document.getElementById("alerts-empty").hidden = alerts.length > 0;
  }

  function renderChanges(changes) {
    var body = document.getElementById("changes-body");
    changes.slice().reverse().slice(0, CHANGES_SHOWN).forEach(function (change) {
      var tr = document.createElement("tr");
      tr.appendChild(el("td", "nowrap", shortStamp(change["日時"])));
      tr.appendChild(productCell(change["商品名"], change["SKU"]));
      tr.appendChild(el("td", "", change["店舗"]));
      var quantity = el("td", "num");
      quantity.appendChild(document.createTextNode(change["変更前"]));
      quantity.appendChild(el("span", "arrow", "→"));
      quantity.appendChild(el("strong", "", change["変更後"]));
      tr.appendChild(quantity);
      tr.appendChild(el("td", "", change["理由"]));
      body.appendChild(tr);
    });
    document.getElementById("changes-wrap").hidden = changes.length === 0;
    document.getElementById("changes-empty").hidden = changes.length > 0;
  }

  function setTile(id, count, unit) {
    var node = document.getElementById(id);
    node.textContent = String(count);
    node.appendChild(el("small", "", unit));
  }

  function renderSummary() {
    var status = state.status;
    setTile("tile-skus", status.skus.length, "件");
    setTile("tile-stores", status.stores.length, "店");
    setTile("tile-pending", (status.pending || []).length, "件");
    setTile("tile-unregistered", (status.unregistered || []).length, "件");

    var updated = document.getElementById("updated");
    updated.textContent = "最終同期 " + status.updated_at;
    updated.appendChild(el("span", "mode" + (status.applied ? "" : " check"), status.applied ? "自動で書きかえ中" : "確認のみ"));

    document.getElementById("sample-banner").hidden = status.mode !== "sample";
    if (status.stopped) {
      var stopped = document.getElementById("stopped-banner");
      stopped.textContent = "前回の同期は行われませんでした: " + status.stopped;
      stopped.hidden = false;
    }
    if (status.warning) {
      var warning = document.getElementById("warning-banner");
      warning.textContent = status.warning;
      warning.hidden = false;
    }
  }

  function bindControls() {
    document.querySelectorAll(".chip[data-filter]").forEach(function (chip) {
      chip.addEventListener("click", function () {
        state.filter = chip.dataset.filter;
        document.querySelectorAll(".chip[data-filter]").forEach(function (other) {
          other.setAttribute("aria-pressed", String(other === chip));
        });
        renderStock();
      });
    });
  }

  function fetchCsv(path) {
    return fetch(path, { cache: "no-cache" }).then(function (r) {
      if (r.status === 404) return "";
      if (!r.ok) throw new Error(path + ": " + r.status);
      return r.text();
    });
  }

  Promise.all([
    fetch("data/status.json", { cache: "no-cache" }).then(function (r) { return r.ok ? r.json() : null; }),
    fetchCsv("data/changes.csv"),
    fetchCsv("data/alerts.csv")
  ]).then(function (results) {
    var status = results[0];
    if (!status || !status.skus) {
      document.getElementById("updated").textContent = "";
      document.getElementById("no-data").hidden = false;
      if (status && status.stopped) {
        var stopped = document.getElementById("stopped-banner");
        stopped.textContent = "同期は行われませんでした: " + status.stopped;
        stopped.hidden = false;
      }
      return;
    }
    state.status = status;
    document.getElementById("content").hidden = false;
    renderSummary();
    renderStock();
    renderAlerts(toObjects(results[2]));
    renderChanges(toObjects(results[1]));
    bindControls();
    document.dispatchEvent(new CustomEvent("app:ready", { detail: status }));
  }).catch(function (error) {
    console.error(error);
    document.getElementById("updated").textContent = "";
    document.getElementById("load-error").hidden = false;
  });
})();
