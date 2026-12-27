// 画面の計算部分。在庫をそろえる計算は src/stock_sync/sync.py と同じ決まりで、
// 画面の「ためす」欄と表の絞り込みに使う。ブラウザでは window.SyncLogic、テストでは require で読む。
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.SyncLogic = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  var REASON_FIRST = "初回(基準の店舗に合わせる)";
  var REASON_SOLD = "ほかの店舗で売れた分を反映";
  var REASON_ADDED = "入荷・在庫の追加を反映";
  var REASON_FIX = "ずれの修正";

  var NOTE_OK = "そろっています";
  var NOTE_UNREGISTERED = "未登録の店舗あり";
  var NOTE_OVERSOLD = "売り越しの可能性";
  var NOTE_NO_BASE = "基準の店舗に未登録";
  var NOTE_OUT = "在庫切れ";
  var NOTE_PENDING = "そろっていません";

  var KINDS = [
    { id: "sold", label: "売れた分", reason: REASON_SOLD },
    { id: "added", label: "入荷", reason: REASON_ADDED },
    { id: "first", label: "初回", reason: REASON_FIRST },
    { id: "fix", label: "ずれの修正", reason: REASON_FIX }
  ];

  function has(object, key) {
    return Object.prototype.hasOwnProperty.call(object, key);
  }

  function isNumber(value) {
    return typeof value === "number" && !isNaN(value);
  }

  // status.json から、画面で動かせる「今の状態」を作る
  //   stocks … 店ごとの今の在庫数(未登録の店には商品を入れない)
  //   prev   … 前回そろえたときの記録(共有在庫と、店ごとの数)
  function fromStatus(status) {
    var storeIds = status.stores.map(function (s) { return s.id; });
    var stocks = {};
    var prev = {};
    var names = {};
    storeIds.forEach(function (id) { stocks[id] = {}; });
    status.skus.forEach(function (item) {
      names[item.sku] = item.name;
      var stores = {};
      storeIds.forEach(function (id) {
        var quantity = item.quantities[id];
        if (isNumber(quantity)) {
          stocks[id][item.sku] = quantity;
          stores[id] = quantity;
        }
      });
      if (isNumber(item.shared)) prev[item.sku] = { shared: item.shared, stores: stores };
    });
    return { storeIds: storeIds, primary: status.primary, stocks: stocks, prev: prev, names: names };
  }

  function copy(world) {
    return JSON.parse(JSON.stringify(world));
  }

  // 店で1個売れた(0個の店では売れない)。足すときは count にマイナスを渡す
  function sell(world, storeId, sku, count) {
    var next = copy(world);
    var stock = next.stocks[storeId];
    if (!stock || !has(stock, sku)) return next;
    var amount = count === undefined ? 1 : count;
    if (amount > 0 && stock[sku] < amount) return next;
    stock[sku] -= amount;
    return next;
  }

  function canSell(world, storeId, sku) {
    var stock = world.stocks[storeId];
    return !!stock && has(stock, sku) && stock[sku] > 0;
  }

  // 何をどう書きかえるかを決める(sync.py の make_plan と同じ)
  function makePlan(world) {
    var storeIds = world.storeIds;
    var plan = { changes: [], statuses: [], oversold: [], unregistered: [], state: {} };
    var seen = {};
    storeIds.forEach(function (id) {
      Object.keys(world.stocks[id] || {}).forEach(function (sku) { seen[sku] = true; });
    });

    Object.keys(seen).sort().forEach(function (sku) {
      var present = storeIds.filter(function (id) { return has(world.stocks[id], sku); });
      var name = world.names[sku] || sku;
      storeIds.forEach(function (id) {
        if (present.indexOf(id) === -1) plan.unregistered.push({ sku: sku, name: name, store: id });
      });

      var quantityOf = function (id) { return world.stocks[id][sku]; };
      var quantities = {};
      var previous = world.prev[sku];
      var shared;
      var reason;
      var oversold = false;

      if (!previous) {
        if (present.indexOf(world.primary) === -1) {
          storeIds.forEach(function (id) { quantities[id] = present.indexOf(id) === -1 ? null : quantityOf(id); });
          plan.statuses.push({ sku: sku, name: name, shared: null, quantities: quantities, note: NOTE_NO_BASE });
          return;
        }
        shared = quantityOf(world.primary);
        reason = REASON_FIRST;
      } else {
        var delta = 0;
        present.forEach(function (id) {
          if (has(previous.stores, id)) delta += quantityOf(id) - previous.stores[id];
        });
        shared = previous.shared + delta;
        reason = delta < 0 ? REASON_SOLD : delta > 0 ? REASON_ADDED : REASON_FIX;
      }

      if (shared < 0) {
        plan.oversold.push({ sku: sku, name: name, short: -shared });
        oversold = true;
        shared = 0;
      }

      present.forEach(function (id) {
        if (quantityOf(id) !== shared) {
          plan.changes.push({ sku: sku, name: name, store: id, before: quantityOf(id), after: shared, reason: reason });
        }
      });

      var note = oversold ? NOTE_OVERSOLD
        : present.length < storeIds.length ? NOTE_UNREGISTERED
        : shared === 0 ? NOTE_OUT
        : NOTE_OK;
      storeIds.forEach(function (id) { quantities[id] = present.indexOf(id) === -1 ? null : shared; });
      plan.statuses.push({ sku: sku, name: name, shared: shared, quantities: quantities, note: note });
      var stores = {};
      present.forEach(function (id) { stores[id] = shared; });
      plan.state[sku] = { shared: shared, stores: stores };
    });
    return plan;
  }

  // 同期を1回行う。apply が false なら「確認だけ」で、店の在庫も前回の記録も変えない
  function sync(world, apply) {
    var plan = makePlan(world);
    var next = copy(world);
    var statuses = plan.statuses.map(function (s) { return JSON.parse(JSON.stringify(s)); });
    if (apply) {
      plan.changes.forEach(function (change) { next.stocks[change.store][change.sku] = change.after; });
      Object.keys(plan.state).forEach(function (sku) { next.prev[sku] = plan.state[sku]; });
    } else {
      // まだそろっていない在庫は「今の実際の数」を見せる
      var bySku = {};
      statuses.forEach(function (s) { bySku[s.sku] = s; });
      plan.changes.forEach(function (change) {
        var status = bySku[change.sku];
        status.quantities[change.store] = change.before;
        if (status.note === NOTE_OK) status.note = NOTE_PENDING;
      });
    }
    return { world: next, plan: plan, statuses: statuses, applied: !!apply };
  }

  // 同期の前(売れた直後)に、表へ出す状態。店ごとの数はそのまま、ずれていれば「そろっていません」
  function liveStatuses(world, baseStatuses) {
    return baseStatuses.map(function (base) {
      var item = JSON.parse(JSON.stringify(base));
      var previous = world.prev[item.sku];
      var moved = false;
      world.storeIds.forEach(function (id) {
        if (!has(world.stocks[id], item.sku)) { item.quantities[id] = null; return; }
        var quantity = world.stocks[id][item.sku];
        item.quantities[id] = quantity;
        if (previous && has(previous.stores, id) && previous.stores[id] !== quantity) moved = true;
        if (previous && quantity !== previous.shared) moved = true;
      });
      if (previous) item.shared = previous.shared;
      if (moved) item.note = NOTE_PENDING;
      return item;
    });
  }

  function kindOf(reason) {
    for (var i = 0; i < KINDS.length; i++) if (KINDS[i].reason === reason) return KINDS[i].id;
    return "fix";
  }

  function kindLabel(reason) {
    var id = kindOf(reason);
    for (var i = 0; i < KINDS.length; i++) if (KINDS[i].id === id) return KINDS[i].label;
    return reason;
  }

  // 履歴の絞り込み。filter = { kind: "all" | 種類, store: "all" | 店舗名, text: 商品名かSKUの一部 }
  function filterChanges(rows, filter) {
    var f = filter || {};
    var text = String(f.text || "").trim().toLowerCase();
    return rows.filter(function (row) {
      if (f.kind && f.kind !== "all" && kindOf(row["理由"]) !== f.kind) return false;
      if (f.store && f.store !== "all" && row["店舗"] !== f.store) return false;
      if (text && (row["商品名"] + " " + row["SKU"]).toLowerCase().indexOf(text) === -1) return false;
      return true;
    });
  }

  function kindCounts(rows) {
    var counts = { all: rows.length };
    KINDS.forEach(function (kind) { counts[kind.id] = 0; });
    rows.forEach(function (row) { counts[kindOf(row["理由"])] += 1; });
    return counts;
  }

  function isLinkedEverywhere(item) {
    return Object.keys(item.quantities).every(function (id) { return isNumber(item.quantities[id]); });
  }

  function isAttention(item) {
    return item.note !== NOTE_OK && item.note !== NOTE_OUT;
  }

  // 在庫の表の絞り込み
  function filterSkus(skus, filter) {
    return skus.filter(function (item) {
      if (filter === "attention") return isAttention(item);
      if (filter === "out") return item.shared === 0;
      if (filter === "unlinked") return !isLinkedEverywhere(item);
      return true;
    });
  }

  function skuCounts(skus) {
    return {
      all: skus.length,
      attention: filterSkus(skus, "attention").length,
      out: filterSkus(skus, "out").length,
      unlinked: filterSkus(skus, "unlinked").length
    };
  }

  // 店ごとのまとめ(読めた商品の数、未連携の数、最後に書きかえた日時)
  function storeSummaries(status, changes) {
    return status.stores.map(function (store) {
      var linked = 0;
      var unlinked = [];
      status.skus.forEach(function (item) {
        if (isNumber(item.quantities[store.id])) linked += 1;
        else unlinked.push(item.sku);
      });
      var last = "";
      var writes = 0;
      (changes || []).forEach(function (row) {
        if (row["店舗"] !== store.name) return;
        writes += 1;
        if (row["日時"] > last) last = row["日時"];
      });
      return {
        id: store.id, name: store.name, primary: store.id === status.primary,
        linked: linked, unlinked: unlinked, writes: writes, lastWrite: last
      };
    });
  }

  // 冒頭の一文
  function headline(status) {
    var counts = skuCounts(status.skus);
    var pending = status.skus.filter(function (i) { return i.note === NOTE_PENDING; }).length;
    var parts = [status.skus.length + "商品を" + status.stores.length + "店舗でそろえています。"];
    parts.push(pending ? "数がずれている商品が" + pending + "件あります。" : "数のずれはありません。");
    if (counts.unlinked) parts.push("一部の店にない商品が" + counts.unlinked + "件、");
    parts.push("在庫切れが" + counts.out + "件です。");
    return parts.join("");
  }

  // "2026-11-28 08:30" に分を足す
  function addMinutes(stamp, minutes) {
    var p = String(stamp).split(/[- :]/).map(Number);
    if (p.length < 5 || p.some(isNaN)) return stamp;
    var date = new Date(Date.UTC(p[0], p[1] - 1, p[2], p[3], p[4] + minutes));
    var two = function (n) { return (n < 10 ? "0" : "") + n; };
    return date.getUTCFullYear() + "-" + two(date.getUTCMonth() + 1) + "-" + two(date.getUTCDate()) +
      " " + two(date.getUTCHours()) + ":" + two(date.getUTCMinutes());
  }

  function shortStamp(stamp) {
    var p = String(stamp).split(/[- :]/);
    return p.length >= 5 ? Number(p[1]) + "/" + Number(p[2]) + " " + p[3] + ":" + p[4] : String(stamp);
  }

  // 同期の結果を、履歴の行(CSVと同じ形)にする
  function changeRows(result, stamp, storeNames) {
    return result.plan.changes.map(function (change) {
      return {
        "日時": stamp, "SKU": change.sku, "商品名": change.name, "店舗": storeNames[change.store],
        "変更前": String(change.before), "変更後": String(change.after), "理由": change.reason,
        demo: true, planned: !result.applied
      };
    });
  }

  // 実際の同期が「確認のみ」だったときの、書きかえる予定(status.json の pending)を履歴の行にする
  function pendingRows(status) {
    return (status.pending || []).map(function (item) {
      return {
        "日時": status.updated_at, "SKU": item.sku, "商品名": item.name, "店舗": item.store,
        "変更前": String(item.before), "変更後": String(item.after), "理由": item.reason, planned: true
      };
    });
  }

  function alertRows(result, stamp) {
    return result.plan.oversold.map(function (item) {
      return {
        "日時": stamp, "種類": NOTE_OVERSOLD, "SKU": item.sku, "商品名": item.name,
        "内容": "在庫より " + item.short + "個多く売れました。注文の確認が必要です", demo: true
      };
    });
  }

  // 通知の見本(notify.py と同じ並び)
  function notifyText(result, stamp) {
    if (!result.plan.oversold.length) return "";
    var lines = ["【在庫の同期】" + stamp, "⚠ 売り越しの可能性 " + result.plan.oversold.length + "件"];
    result.plan.oversold.forEach(function (item) {
      lines.push("・" + item.name + "(" + item.sku + "): " + item.short + "個不足。注文の確認が必要です");
    });
    return lines.join("\n");
  }

  // CSVで式として動かないように付けた、先頭の ' を外す(main.py の csv_safe の逆)
  function fromCsv(value) {
    return String(value).replace(/^'(?=[=+\-@\t\r\n])/, "");
  }

  function stripSample(name) {
    return String(name).replace(/^【サンプル】/, "");
  }

  return {
    REASON_FIRST: REASON_FIRST, REASON_SOLD: REASON_SOLD, REASON_ADDED: REASON_ADDED, REASON_FIX: REASON_FIX,
    NOTE_OK: NOTE_OK, NOTE_UNREGISTERED: NOTE_UNREGISTERED, NOTE_OVERSOLD: NOTE_OVERSOLD,
    NOTE_NO_BASE: NOTE_NO_BASE, NOTE_OUT: NOTE_OUT, NOTE_PENDING: NOTE_PENDING,
    KINDS: KINDS,
    fromStatus: fromStatus, sell: sell, canSell: canSell, makePlan: makePlan, sync: sync,
    liveStatuses: liveStatuses, kindOf: kindOf, kindLabel: kindLabel,
    filterChanges: filterChanges, kindCounts: kindCounts,
    filterSkus: filterSkus, skuCounts: skuCounts, isAttention: isAttention,
    storeSummaries: storeSummaries, headline: headline,
    addMinutes: addMinutes, shortStamp: shortStamp,
    changeRows: changeRows, pendingRows: pendingRows, alertRows: alertRows, notifyText: notifyText, fromCsv: fromCsv, stripSample: stripSample
  };
});
