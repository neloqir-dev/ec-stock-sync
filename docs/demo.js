// 画面の演出とデモ:1つの店で売れると、共有在庫を通してほかの店にも伝わる様子を見せる。
// 本番と同じ考え方(前回そろえたときからの差を合計する)で計算する。画面の中だけの再現で、どこにも通信しない。
(function () {
  "use strict";

  var SYNC_DELAY_MS = 1100;
  var STEP_MS = 420;
  var LOG_LINES = 4;
  var reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  var status = null;
  var sim = null;   // { shared, stores: {id: {now, last, node, value}} }
  var timer = 0;

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function log(text, kind) {
    var list = document.getElementById("wire-log");
    list.insertBefore(el("li", kind || "", text), list.firstChild);
    while (list.children.length > LOG_LINES) list.removeChild(list.lastChild);
  }

  function setValue(node, value) {
    node.textContent = String(value);
    node.classList.remove("is-bump");
    void node.offsetWidth;
    node.classList.add("is-bump");
  }

  function build(sku) {
    clearTimeout(timer);
    var item = status.skus.filter(function (s) { return s.sku === sku; })[0];
    var nodes = document.getElementById("nodes");
    nodes.textContent = "";
    document.getElementById("wire-log").textContent = "";
    sim = { shared: item.shared || 0, stores: {} };

    status.stores.forEach(function (store) {
      var quantity = item.quantities[store.id];
      var node = el("div", "node");
      node.appendChild(el("span", "node-name", store.name.replace("【サンプル】", "")));
      if (quantity === null || quantity === undefined) {
        node.classList.add("is-missing");
        node.appendChild(el("span", "node-value", "未登録"));
        nodes.appendChild(node);
        return;
      }
      var value = el("span", "node-value", String(sim.shared));
      node.appendChild(value);
      var button = el("button", "node-button", "この店で1個売れた");
      button.type = "button";
      button.addEventListener("click", function () { sell(store); });
      node.appendChild(button);
      nodes.appendChild(node);
      sim.stores[store.id] = { now: sim.shared, last: sim.shared, node: node, value: value, button: button, name: store.name.replace("【サンプル】", "") };
    });
    document.getElementById("hub-value").textContent = String(sim.shared);
    refreshButtons();
  }

  function refreshButtons() {
    Object.keys(sim.stores).forEach(function (id) {
      sim.stores[id].button.disabled = sim.stores[id].now <= 0;
    });
  }

  function sell(store) {
    var entry = sim.stores[store.id];
    if (entry.now <= 0) return;
    entry.now -= 1;
    setValue(entry.value, entry.now);
    entry.node.classList.add("is-source");
    log(entry.name + " で1個売れました(この店の在庫 " + entry.now + ")");
    refreshButtons();
    clearTimeout(timer);
    timer = setTimeout(sync, reduceMotion ? 0 : SYNC_DELAY_MS);
  }

  function sync() {
    var ids = Object.keys(sim.stores);
    // 前回そろえたときからの差を合計する(マイナスが売れた数)
    var delta = ids.reduce(function (sum, id) { return sum + (sim.stores[id].now - sim.stores[id].last); }, 0);
    var shared = sim.shared + delta;
    var short = 0;
    if (shared < 0) { short = -shared; shared = 0; }

    var hub = document.getElementById("hub");
    var bus = document.getElementById("bus");
    var step = reduceMotion ? 0 : STEP_MS;
    bus.classList.add("is-pulse");
    setTimeout(function () {
      hub.classList.add("is-pulse");
      setValue(document.getElementById("hub-value"), shared);
    }, step);
    setTimeout(function () {
      var changed = [];
      ids.forEach(function (id) {
        var entry = sim.stores[id];
        if (entry.now !== shared) { changed.push(entry.name); setValue(entry.value, shared); entry.node.classList.add("is-target"); }
        entry.now = shared;
        entry.last = shared;
      });
      sim.shared = shared;
      if (short) log("売り越し: 在庫より " + short + "個多く売れました。注文の確認が必要です", "is-alert");
      log("同期: 共有在庫を " + shared + " にして、" + (changed.length ? changed.join("・") + " に反映しました" : "全店舗がそろっています"), "is-sync");
      refreshButtons();
    }, step * 2);
    setTimeout(function () {
      bus.classList.remove("is-pulse");
      hub.classList.remove("is-pulse");
      ids.forEach(function (id) { sim.stores[id].node.classList.remove("is-source", "is-target"); });
    }, step * 4);
  }

  document.addEventListener("app:ready", function (event) {
    status = event.detail;
    var select = document.getElementById("diagram-sku");
    status.skus.filter(function (s) { return s.shared; }).forEach(function (s) {
      select.appendChild(new Option(s.name.replace("【サンプル】", "") + "(" + s.sku + ")", s.sku));
    });
    if (!select.options.length) { document.getElementById("diagram").hidden = true; return; }
    select.addEventListener("change", function () { build(select.value); });
    build(select.value);
  });
})();
