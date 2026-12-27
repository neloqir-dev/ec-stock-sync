// 画面:data/status.json(今の在庫)と changes.csv・alerts.csv(履歴)を読んで表示する。
// 上の「ためす」欄は画面の中だけで在庫を動かし、同じ計算(logic.js)で表と履歴に反映する。
(function () {
  "use strict";

  var L = window.SyncLogic;
  var PAGE = 20;
  var CRATES_MAX = 60;

  var state = {
    status: null,
    csvChanges: [],
    csvAlerts: [],
    world: null,
    base: [],          // 最後に書きこんだ同期のあとの、商品ごとの状態
    demoChanges: [],   // ためした同期で書きかえた行
    planned: [],       // 「確認だけ」で出た、書きかえる予定の行
    realPlanned: [],   // 実際の同期が「確認のみ」のときの、書きかえる予定(status.json の pending)
    demoAlerts: [],
    clock: "",
    mode: "apply",
    sku: "",
    stockFilter: "all",
    kind: "all",
    store: "all",
    text: "",
    shown: PAGE,
    result: null,
    sold: {}            // 前回の同期からあとに、どの店で何個動いたか
  };

  function $(id) { return document.getElementById(id); }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }

  function num(value) { return Number(value).toLocaleString("ja-JP"); }

  function signed(value) { return (value > 0 ? "+" : "−") + num(Math.abs(value)); }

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
      head.forEach(function (name, i) { item[name] = L.fromCsv(r[i] || ""); });
      return item;
    });
  }

  // 店ごとの印(色だけに頼らず、形でも見分けられるようにする)
  function storeIndexByName(name) {
    var stores = state.status.stores;
    for (var i = 0; i < stores.length; i++) if (stores[i].name === name) return i;
    return -1;
  }

  function mark(index) {
    var node = el("span", "mark m" + (index % 4));
    node.setAttribute("aria-hidden", "true");
    return node;
  }

  function storeLabel(index, name) {
    var node = el("span", "store");
    node.appendChild(mark(index));
    node.appendChild(el("span", "", L.stripSample(name)));
    return node;
  }

  function badge(note) {
    var kind = note === L.NOTE_OK ? "ok"
      : note === L.NOTE_OUT ? "out"
      : note === L.NOTE_OVERSOLD ? "over"
      : note === L.NOTE_PENDING ? "pending"
      : "unlinked";
    var sign = { ok: "✓", out: "0", over: "!", pending: "≠", unlinked: "–" }[kind];
    var node = el("span", "badge badge-" + kind);
    var s = el("i", "", sign);
    s.setAttribute("aria-hidden", "true");
    node.appendChild(s);
    node.appendChild(document.createTextNode(note));
    return node;
  }

  function statuses() {
    return L.liveStatuses(state.world, state.base);
  }

  function names() {
    var map = {};
    state.status.stores.forEach(function (s) { map[s.id] = s.name; });
    return map;
  }

  // ---------- 冒頭 ----------

  function renderTop() {
    var status = state.status;
    var top = $("updated");
    top.textContent = "";
    top.appendChild(el("span", "", "最後の同期 " + L.shortStamp(status.updated_at)));
    top.appendChild(el("span", "", "30分ごとが目安"));
    top.appendChild(el("span", "top-mode", status.applied ? "自動で書きかえ中" : "確認だけ(書きかえていません)"));
  }

  // ---------- ためす ----------

  function renderPick() {
    var select = $("try-sku");
    select.textContent = "";
    statuses().forEach(function (item) {
      var option = el("option", "", L.stripSample(item.name) + "(共有在庫 " + (item.shared === null ? "–" : item.shared) + ")");
      option.value = item.sku;
      if (item.sku === state.sku) option.selected = true;
      select.appendChild(option);
    });
  }

  function renderCounters() {
    var list = $("counters");
    list.textContent = "";
    var previous = state.world.prev[state.sku];
    state.status.stores.forEach(function (store, index) {
      var li = el("li", "counter");
      li.appendChild(storeLabel(index, store.name));
      var stock = state.world.stocks[store.id];
      var linked = Object.prototype.hasOwnProperty.call(stock, state.sku);
      if (!linked) {
        li.classList.add("is-unlinked");
        li.appendChild(el("p", "counter-num", "–"));
        li.appendChild(el("p", "counter-note", "この店にはない商品です。同期では触りません"));
      } else {
        var quantity = stock[state.sku];
        var before = previous && previous.stores[store.id] !== undefined ? previous.stores[store.id] : quantity;
        var moved = quantity - before;
        var value = el("p", "counter-num", num(quantity));
        li.appendChild(value);
        var note = el("p", "counter-note");
        if (moved !== 0) {
          li.classList.add("is-moved");
          note.textContent = "前回の同期から " + signed(moved) + "個";
        } else if (previous && quantity !== previous.shared) {
          li.classList.add("is-moved");
          note.textContent = "まだ " + num(previous.shared) + "個にそろっていません";
        } else {
          note.textContent = "前回の同期のまま";
        }
        li.appendChild(note);
        var button = el("button", "sell", quantity > 0 ? "1個売れた" : "売り切れ");
        button.type = "button";
        button.disabled = quantity <= 0;
        button.setAttribute("aria-label", L.stripSample(store.name) + "で1個売れた");
        button.addEventListener("click", function () { onSell(store.id); });
        li.appendChild(button);
      }
      list.appendChild(li);
    });
  }

  function renderShelf() {
    var previous = state.world.prev[state.sku];
    var shared = previous ? previous.shared : 0;
    $("shelf-num").textContent = previous ? num(shared) : "–";
    var crates = $("crates");
    crates.textContent = "";
    var shownCount = Math.min(shared, CRATES_MAX);
    for (var i = 0; i < shownCount; i++) crates.appendChild(el("span", "crate"));
    if (shared > CRATES_MAX) crates.appendChild(el("span", "crate-more", "ほか" + (shared - CRATES_MAX)));
    if (shared === 0) crates.appendChild(el("span", "crate-none", "棚は空です"));
    $("shelf").classList.toggle("is-empty", shared === 0);
  }

  function renderRun() {
    var next = L.addMinutes(state.clock, 30);
    $("try-clock").textContent = "いまは " + L.shortStamp(state.clock) + " のあと。次の同期は " + next.slice(11) + " です";
    $("try-sync").textContent = state.mode === "apply" ? "同期する(書きこむ)" : "同期する(確認だけ)";
    Array.prototype.forEach.call(document.querySelectorAll(".mode button"), function (button) {
      button.setAttribute("aria-pressed", String(button.dataset.mode === state.mode));
    });
    var primary = state.status.stores.filter(function (s) { return s.id === state.status.primary; })[0];
    $("try-restock").textContent = "10個入荷した(" + L.stripSample(primary.name) + "に足す)";
    $("try-restock").disabled = !Object.prototype.hasOwnProperty.call(state.world.stocks[primary.id], state.sku);
  }

  function renderResult() {
    var box = $("try-result");
    box.textContent = "";
    var result = state.result;
    if (!result) {
      var soldNow = Object.keys(state.sold).length > 0;
      box.appendChild(el("p", "result-idle", soldNow
        ? "売れた店の数だけが減りました。ほかの店はまだ古い数のままです。「同期する」を押すと、そろえます。"
        : "どれかの店の「1個売れた」を押してから、「同期する」を押します。実際は30分ごとを目安に、自動で同期します。"));
      return;
    }
    var storeNames = names();
    var title = el("p", "result-title", L.shortStamp(result.stamp) + " の同期" + (result.applied ? "" : "(確認だけ)"));
    box.appendChild(title);
    if (!result.plan.changes.length && !result.plan.oversold.length) {
      box.appendChild(el("p", "", "前回から数が動いた店はないので、何も書きかえませんでした。"));
      return;
    }
    var list = el("ul", "result-list");
    result.plan.changes.forEach(function (change) {
      var li = el("li");
      li.appendChild(storeLabel(storeIndexByName(storeNames[change.store]), storeNames[change.store]));
      li.appendChild(el("span", "result-name", L.stripSample(change.name)));
      li.appendChild(el("b", "", num(change.before) + " → " + num(change.after)));
      li.appendChild(el("span", "result-verb", result.applied ? "に書きかえました" : "に書きかえる予定です"));
      list.appendChild(li);
    });
    box.appendChild(list);
    if (!result.applied) {
      box.appendChild(el("p", "result-note", "「確認だけ」なので、店の数は変えていません。予定は下の履歴の先頭にも出ています。内容を確かめてから「書きこむ」に切りかえます。"));
    }
    if (result.plan.oversold.length) {
      var over = el("div", "result-over");
      over.appendChild(el("p", "result-over-title", "売り越しの可能性があります"));
      result.plan.oversold.forEach(function (item) {
        over.appendChild(el("p", "", L.stripSample(item.name) + "が、在庫より " + item.short + "個多く売れました。" + (result.applied
          ? "数は0にそろえ、下の「人の確認が必要な出来事」に記録しました。"
          : "「書きこむ」で同期すると、数を0にそろえ、下の「人の確認が必要な出来事」に記録します。")));
      });
      over.appendChild(el("p", "result-over-sub", "このとき送る通知(見本。この画面からは送りません)"));
      over.appendChild(el("pre", "notify", L.notifyText(result, result.stamp)));
      box.appendChild(over);
    }
  }

  function renderTry() {
    renderPick();
    renderCounters();
    renderShelf();
    renderRun();
    renderResult();
  }

  function onSell(storeId) {
    if (!L.canSell(state.world, storeId, state.sku)) return;
    state.world = L.sell(state.world, storeId, state.sku);
    state.sold[storeId + "/" + state.sku] = true;
    state.result = null;
    renderAll();
  }

  function onRestock() {
    state.world = L.sell(state.world, state.status.primary, state.sku, -10);
    state.sold[state.status.primary + "/" + state.sku] = true;
    state.result = null;
    renderAll();
  }

  function onSync() {
    var apply = state.mode === "apply";
    var result = L.sync(state.world, apply);
    var stamp = L.addMinutes(state.clock, 30);
    result.stamp = stamp;
    state.clock = stamp;
    var rows = L.changeRows(result, stamp, names());
    if (apply) {
      state.world = result.world;
      state.base = result.statuses;
      state.demoChanges = rows.concat(state.demoChanges);
      state.demoAlerts = L.alertRows(result, stamp).concat(state.demoAlerts);
      state.planned = [];
      state.sold = {};
    } else {
      state.planned = rows;
    }
    state.result = result;
    state.shown = PAGE;
    renderAll();
  }

  function onReset() {
    startDemo();
    renderAll();
  }

  function startDemo() {
    state.world = L.fromStatus(state.status);
    state.base = JSON.parse(JSON.stringify(state.status.skus));
    state.demoChanges = [];
    state.demoAlerts = [];
    state.planned = [];
    state.sold = {};
    state.result = null;
    state.clock = state.status.updated_at;
    state.shown = PAGE;
  }

  // ---------- 在庫の表 ----------

  function tab(label, count, pressed, onClick) {
    var button = el("button", "tab");
    button.type = "button";
    button.setAttribute("aria-pressed", String(pressed));
    button.appendChild(document.createTextNode(label));
    button.appendChild(el("span", "tab-n", String(count)));
    button.addEventListener("click", onClick);
    return button;
  }

  function renderStock() {
    var all = statuses();
    var counts = L.skuCounts(all);
    var tabs = $("stock-tabs");
    tabs.textContent = "";
    [["all", "すべて"], ["attention", "要確認"], ["out", "在庫切れ"], ["unlinked", "ない店がある"]].forEach(function (pair) {
      tabs.appendChild(tab(pair[1], counts[pair[0]], state.stockFilter === pair[0], function () {
        state.stockFilter = pair[0];
        renderStock();
      }));
    });

    var table = $("stock-table");
    table.textContent = "";
    var stores = state.status.stores;
    table.style.setProperty("--stores", stores.length);

    var head = el("div", "srow shead");
    head.setAttribute("role", "row");
    var h = el("span", "c-name", "商品");
    h.setAttribute("role", "columnheader");
    head.appendChild(h);
    stores.forEach(function (store, index) {
      var cell = el("span", "c-q");
      cell.setAttribute("role", "columnheader");
      cell.appendChild(storeLabel(index, store.name));
      head.appendChild(cell);
    });
    var hs = el("span", "c-q c-shared", "共有在庫");
    hs.setAttribute("role", "columnheader");
    head.appendChild(hs);
    var hn = el("span", "c-note", "状態");
    hn.setAttribute("role", "columnheader");
    head.appendChild(hn);
    table.appendChild(head);

    var shown = L.filterSkus(all, state.stockFilter);
    shown.forEach(function (item) {
      var row = el("div", "srow");
      row.setAttribute("role", "row");
      if (item.sku === state.sku) row.classList.add("is-current");
      var name = el("span", "c-name");
      name.setAttribute("role", "cell");
      name.appendChild(el("span", "pname", L.stripSample(item.name)));
      name.appendChild(el("span", "sku", item.sku));
      row.appendChild(name);
      stores.forEach(function (store, index) {
        var quantity = item.quantities[store.id];
        var cell = el("span", "c-q");
        cell.setAttribute("role", "cell");
        var label = el("span", "q-label");
        label.appendChild(storeLabel(index, store.name));
        cell.appendChild(label);
        if (quantity === null || quantity === undefined) {
          cell.appendChild(el("span", "q q-none", "未連携"));
        } else {
          var differs = item.shared !== null && quantity !== item.shared;
          cell.appendChild(el("span", "q" + (differs ? " q-diff" : ""), num(quantity)));
        }
        row.appendChild(cell);
      });
      var shared = el("span", "c-q c-shared");
      shared.setAttribute("role", "cell");
      shared.appendChild(el("span", "q-label", "共有在庫"));
      shared.appendChild(el("span", "q", item.shared === null ? "–" : num(item.shared)));
      row.appendChild(shared);
      var note = el("span", "c-note");
      note.setAttribute("role", "cell");
      note.appendChild(badge(item.note));
      row.appendChild(note);
      table.appendChild(row);
    });
    table.hidden = shown.length === 0;
    $("stock-empty").hidden = shown.length !== 0;

    var live = JSON.parse(JSON.stringify(state.status));
    live.skus = all;
    $("headline").textContent = L.headline(live);
  }

  // ---------- 店と決まり ----------

  function renderStores() {
    var list = $("stores");
    list.textContent = "";
    var rows = state.demoChanges.concat(state.csvChanges);
    var live = JSON.parse(JSON.stringify(state.status));
    live.skus = statuses();
    L.storeSummaries(live, rows).forEach(function (store, index) {
      var li = el("li");
      var head = el("p", "stores-name");
      head.appendChild(storeLabel(index, store.name));
      if (store.primary) head.appendChild(el("span", "tag", "基準の店"));
      li.appendChild(head);
      var ok = el("p", "stores-ok");
      var sign = el("i", "", "✓");
      sign.setAttribute("aria-hidden", "true");
      ok.appendChild(sign);
      ok.appendChild(document.createTextNode(store.linked + "商品の在庫を読めました"));
      li.appendChild(ok);
      if (store.unlinked.length) {
        li.appendChild(el("p", "stores-miss", "この店にない商品 " + store.unlinked.length + "件(" + store.unlinked.join("、") + ")"));
      }
      li.appendChild(el("p", "stores-last", store.lastWrite
        ? "最後に書きかえたのは " + L.shortStamp(store.lastWrite) + "(これまでに" + num(store.writes) + "回)"
        : "まだ書きかえていません"));
      list.appendChild(li);
    });
    $("stores-note").textContent = state.status.mode === "sample"
      ? "サンプルの店はファイルで再現したもので、実際の店とは通信していません。"
      : "最後の同期のときの結果です。";
  }

  function renderRules() {
    var status = state.status;
    var primary = status.stores.filter(function (s) { return s.id === status.primary; })[0];
    var rules = [
      ["間隔", "30分ごとを目安に、自動で同期します。混雑で数時間あくこともあります。"],
      ["商品の見分け方", "同じ商品コード(SKU)が付いた商品を、同じ商品として扱います。"],
      ["最初の1回", (primary ? L.stripSample(primary.name) : "基準の店") + "の数に、ほかの店を合わせます。2回目からは、売れた分・足した分だけを反映します。"],
      ["ない店がある商品", "その店には触らず、ある店どうしでそろえます。登録もれとして1度だけ知らせます。"],
      ["書きかえを止めるとき", "1店でも在庫を読めなかった回と、一度に半分を超える商品(かつ10商品を超える数)が変わろうとした回は、何も書きかえません。"],
      ["いまの動かし方", status.applied ? "自動で書きかえています。" : "確認だけです。店の数は書きかえていません。"]
    ];
    var dl = $("rules");
    dl.textContent = "";
    rules.forEach(function (rule) {
      dl.appendChild(el("dt", "", rule[0]));
      dl.appendChild(el("dd", "", rule[1]));
    });
  }

  // ---------- 出来事 ----------

  function renderAlerts() {
    var rows = state.demoAlerts.concat(state.csvAlerts.slice().reverse());
    var list = $("alerts");
    list.textContent = "";
    rows.forEach(function (row) {
      var li = el("li", row.demo ? "is-demo" : "");
      var kind = el("span", "akind");
      var sign = el("i", "", "!");
      sign.setAttribute("aria-hidden", "true");
      kind.appendChild(sign);
      kind.appendChild(document.createTextNode(row["種類"]));
      li.appendChild(kind);
      var body = el("div", "abody");
      var title = el("p", "atitle", L.stripSample(row["商品名"]));
      title.appendChild(el("span", "sku", row["SKU"]));
      body.appendChild(title);
      body.appendChild(el("p", "", row["内容"]));
      li.appendChild(body);
      var time = el("p", "atime", L.shortStamp(row["日時"]));
      if (row.demo) time.appendChild(el("span", "tag tag-demo", "いま試した分"));
      li.appendChild(time);
      list.appendChild(li);
    });
    list.hidden = rows.length === 0;
    $("alerts-empty").hidden = rows.length !== 0;
  }

  // ---------- 履歴 ----------

  function allChanges() {
    return state.planned.concat(state.realPlanned, state.demoChanges, state.csvChanges.slice().reverse());
  }

  function renderHistory() {
    var all = allChanges();
    var scoped = L.filterChanges(all, { kind: "all", store: state.store, text: state.text });
    var counts = L.kindCounts(scoped);
    var tabs = $("kind-tabs");
    tabs.textContent = "";
    [{ id: "all", label: "すべて" }].concat(L.KINDS).forEach(function (kind) {
      if (kind.id !== "all" && counts[kind.id] === 0 && state.kind !== kind.id) return;
      tabs.appendChild(tab(kind.label, counts[kind.id], state.kind === kind.id, function () {
        state.kind = kind.id;
        state.shown = PAGE;
        renderHistory();
      }));
    });

    var rows = L.filterChanges(all, { kind: state.kind, store: state.store, text: state.text });
    var list = $("changes");
    list.textContent = "";
    rows.slice(0, state.shown).forEach(function (row) {
      var li = el("li", "lrow" + (row.planned ? " is-planned" : row.demo ? " is-demo" : ""));
      var time = el("span", "l-time", L.shortStamp(row["日時"]));
      li.appendChild(time);
      var name = el("span", "l-name");
      name.appendChild(el("span", "pname", L.stripSample(row["商品名"])));
      name.appendChild(el("span", "sku", row["SKU"]));
      li.appendChild(name);
      var store = el("span", "l-store");
      store.appendChild(storeLabel(storeIndexByName(row["店舗"]), row["店舗"]));
      li.appendChild(store);
      var before = Number(row["変更前"]);
      var after = Number(row["変更後"]);
      var change = el("span", "l-change");
      change.appendChild(el("span", "from", num(before)));
      change.appendChild(el("span", "arrow", "→"));
      change.appendChild(el("b", "", num(after)));
      change.appendChild(el("span", "delta " + (after < before ? "down" : "up"), signed(after - before)));
      li.appendChild(change);
      var why = el("span", "l-why");
      why.appendChild(el("span", "kind kind-" + L.kindOf(row["理由"]), L.kindLabel(row["理由"])));
      if (row.planned) why.appendChild(el("span", "tag tag-plan", "書きかえる予定"));
      else if (row.demo) why.appendChild(el("span", "tag tag-demo", "いま試した分"));
      li.appendChild(why);
      list.appendChild(li);
    });
    list.hidden = rows.length === 0;
    $("changes-empty").hidden = rows.length !== 0;
    $("changes-count").textContent = rows.length
      ? num(rows.length) + "件のうち、新しい順に" + num(Math.min(state.shown, rows.length)) + "件を出しています。"
      : "";
    var more = $("changes-more");
    more.hidden = rows.length <= state.shown;
    more.textContent = "さらに" + Math.min(PAGE, rows.length - state.shown) + "件を表示";
  }

  function renderStoreFilter() {
    var select = $("store-filter");
    select.textContent = "";
    var all = el("option", "", "すべての店");
    all.value = "all";
    select.appendChild(all);
    state.status.stores.forEach(function (store) {
      var option = el("option", "", L.stripSample(store.name));
      option.value = store.name;
      select.appendChild(option);
    });
    select.value = state.store;
  }

  function renderAll() {
    renderTry();
    renderStock();
    renderStores();
    renderAlerts();
    renderHistory();
  }

  function bind() {
    $("try-sku").addEventListener("change", function (event) {
      state.sku = event.target.value;
      state.result = null;
      renderAll();
    });
    $("try-low").addEventListener("click", function () {
      // 2店以上にあって、残りがいちばん少ない(0でない)商品
      var best = null;
      statuses().forEach(function (item) {
        var linked = Object.keys(item.quantities).filter(function (id) { return item.quantities[id] !== null; }).length;
        if (linked < 2 || !item.shared) return;
        if (!best || item.shared < best.shared) best = item;
      });
      if (best) { state.sku = best.sku; state.result = null; renderAll(); }
    });
    Array.prototype.forEach.call(document.querySelectorAll(".mode button"), function (button) {
      button.addEventListener("click", function () {
        state.mode = button.dataset.mode;
        if (state.mode === "apply") state.planned = [];
        state.result = null;
        renderAll();
      });
    });
    $("try-sync").addEventListener("click", onSync);
    $("try-restock").addEventListener("click", onRestock);
    $("try-reset").addEventListener("click", onReset);
    $("store-filter").addEventListener("change", function (event) {
      state.store = event.target.value;
      state.shown = PAGE;
      renderHistory();
    });
    $("text-filter").addEventListener("input", function (event) {
      state.text = event.target.value;
      state.shown = PAGE;
      renderHistory();
    });
    $("changes-more").addEventListener("click", function () {
      state.shown += PAGE;
      renderHistory();
    });
  }

  function show(status, changesText, alertsText) {
    state.status = status;
    state.csvChanges = toObjects(changesText);
    state.csvAlerts = toObjects(alertsText);
    state.realPlanned = status.applied ? [] : L.pendingRows(status);
    $("sample-banner").hidden = status.mode !== "sample";
    if (status.stopped) {
      $("stopped-banner").textContent = "同期を止めています: " + status.stopped;
      $("stopped-banner").hidden = false;
    }
    if (status.warning) {
      $("warning-banner").textContent = status.warning;
      $("warning-banner").hidden = false;
    }
    if (!status.skus || !status.skus.length) {
      $("no-data").hidden = false;
      $("updated").textContent = "";
      return;
    }
    state.sku = status.skus[0].sku;
    startDemo();
    renderTop();
    renderStoreFilter();
    renderRules();
    bind();
    renderAll();
    $("content").hidden = false;
  }

  function text(url) {
    return fetch(url, { cache: "no-store" }).then(function (response) {
      if (!response.ok) throw new Error(url);
      return response.text();
    });
  }

  Promise.all([
    text("data/status.json").then(JSON.parse),
    text("data/changes.csv").catch(function () { return ""; }),
    text("data/alerts.csv").catch(function () { return ""; })
  ]).then(function (parts) {
    show(parts[0], parts[1], parts[2]);
  }).catch(function () {
    $("updated").textContent = "";
    $("load-error").hidden = false;
  });
})();
