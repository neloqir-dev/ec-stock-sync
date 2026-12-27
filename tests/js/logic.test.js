// 画面の計算部分(docs/logic.js)のテスト。在庫をそろえる計算は tests/test_sync.py と同じ例で確かめる
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const L = require("../../docs/logic.js");

function world(stocks, prev, primary) {
  const names = {};
  Object.values(stocks).forEach((s) => Object.keys(s).forEach((sku) => { names[sku] = "商品" + sku; }));
  return { storeIds: Object.keys(stocks), primary: primary || "a", stocks, prev: prev || {}, names };
}
const flat = (plan) => plan.changes.map((c) => [c.sku, c.store, c.before, c.after]);

test("初回は基準の店舗に合わせる", () => {
  const plan = L.makePlan(world({ a: { X: 10 }, b: { X: 7 }, c: { X: 12 } }));
  assert.deepEqual(flat(plan), [["X", "b", 7, 10], ["X", "c", 12, 10]]);
  assert.equal(plan.changes[0].reason, L.REASON_FIRST);
  assert.deepEqual(plan.state, { X: { shared: 10, stores: { a: 10, b: 10, c: 10 } } });
});

test("複数の店で売れた数を合計して引く", () => {
  const plan = L.makePlan(world({ a: { X: 8 }, b: { X: 9 }, c: { X: 10 } }, { X: { shared: 10, stores: { a: 10, b: 10, c: 10 } } }));
  assert.deepEqual(flat(plan), [["X", "a", 8, 7], ["X", "b", 9, 7], ["X", "c", 10, 7]]);
  assert.equal(plan.statuses[0].shared, 7);
  assert.equal(plan.statuses[0].note, L.NOTE_OK);
});

test("動きがなければ何も書きかえない", () => {
  const plan = L.makePlan(world({ a: { X: 5 }, b: { X: 5 } }, { X: { shared: 5, stores: { a: 5, b: 5 } } }));
  assert.deepEqual(plan.changes, []);
});

test("入荷はほかの店にも足す", () => {
  const plan = L.makePlan(world({ a: { X: 15 }, b: { X: 5 } }, { X: { shared: 5, stores: { a: 5, b: 5 } } }));
  assert.deepEqual(flat(plan), [["X", "b", 5, 15]]);
  assert.equal(plan.changes[0].reason, L.REASON_ADDED);
});

test("最後の1個が2店で売れたら、売り越しとして記録し0にそろえる", () => {
  const plan = L.makePlan(world({ a: { X: 0 }, b: { X: 0 }, c: { X: 1 } }, { X: { shared: 1, stores: { a: 1, b: 1, c: 1 } } }));
  assert.deepEqual(plan.oversold, [{ sku: "X", name: "商品X", short: 1 }]);
  assert.deepEqual(flat(plan), [["X", "c", 1, 0]]);
  assert.equal(plan.statuses[0].note, L.NOTE_OVERSOLD);
});

test("ない店がある商品は、その店に触らず未登録として知らせる", () => {
  const plan = L.makePlan(world({ a: { X: 3 }, b: {} }, { X: { shared: 4, stores: { a: 4 } } }));
  assert.deepEqual(plan.unregistered, [{ sku: "X", name: "商品X", store: "b" }]);
  assert.deepEqual(flat(plan), []);
  assert.equal(plan.statuses[0].quantities.b, null);
  assert.equal(plan.statuses[0].note, L.NOTE_UNREGISTERED);
});

test("基準の店にない新しい商品は、書きかえない", () => {
  const plan = L.makePlan(world({ a: {}, b: { Y: 3 } }));
  assert.deepEqual(plan.changes, []);
  assert.equal(plan.statuses[0].note, L.NOTE_NO_BASE);
});

test("売る: 在庫が0の店では売れない", () => {
  const w = world({ a: { X: 1 }, b: { X: 1 } }, { X: { shared: 1, stores: { a: 1, b: 1 } } });
  const once = L.sell(w, "a", "X");
  assert.equal(once.stocks.a.X, 0);
  assert.equal(w.stocks.a.X, 1, "元の状態は変えない");
  assert.equal(L.sell(once, "a", "X").stocks.a.X, 0);
  assert.equal(L.canSell(once, "a", "X"), false);
  assert.equal(L.canSell(once, "b", "X"), true);
});

test("同期(書きこむ): 店の数と前回の記録が新しくなる", () => {
  const w = L.sell(world({ a: { X: 5 }, b: { X: 5 } }, { X: { shared: 5, stores: { a: 5, b: 5 } } }), "a", "X");
  const result = L.sync(w, true);
  assert.deepEqual(result.world.stocks, { a: { X: 4 }, b: { X: 4 } });
  assert.deepEqual(result.world.prev.X, { shared: 4, stores: { a: 4, b: 4 } });
  assert.deepEqual(L.sync(result.world, true).plan.changes, [], "もう一度同期しても二重に引かない");
});

test("同期(確認だけ): 予定は出るが、店の数は変わらない", () => {
  const w = L.sell(world({ a: { X: 5 }, b: { X: 5 } }, { X: { shared: 5, stores: { a: 5, b: 5 } } }), "a", "X");
  const result = L.sync(w, false);
  assert.deepEqual(flat(result.plan), [["X", "b", 5, 4]]);
  assert.deepEqual(result.world.stocks, { a: { X: 4 }, b: { X: 5 } });
  assert.equal(result.statuses[0].quantities.b, 5);
  assert.equal(result.statuses[0].note, L.NOTE_PENDING);
  const rows = L.changeRows(result, "2026-11-28 09:00", { a: "A店", b: "B店" });
  assert.equal(rows[0].planned, true);
  assert.equal(rows[0]["店舗"], "B店");
});

test("売れた直後(同期の前)は、ずれた商品だけ「そろっていません」になる", () => {
  const w = world({ a: { X: 5, Y: 2 }, b: { X: 5, Y: 2 } }, { X: { shared: 5, stores: { a: 5, b: 5 } }, Y: { shared: 2, stores: { a: 2, b: 2 } } });
  const base = L.sync(w, true).statuses;
  const live = L.liveStatuses(L.sell(w, "b", "X"), base);
  assert.equal(live[0].quantities.b, 4);
  assert.equal(live[0].note, L.NOTE_PENDING);
  assert.equal(live[1].note, L.NOTE_OK);
});

test("売り越しの記録と通知文", () => {
  let w = world({ a: { X: 1 }, b: { X: 1 } }, { X: { shared: 1, stores: { a: 1, b: 1 } } });
  w = L.sell(L.sell(w, "a", "X"), "b", "X");
  const result = L.sync(w, true);
  const alerts = L.alertRows(result, "2026-11-28 09:00");
  assert.equal(alerts.length, 1);
  assert.match(alerts[0]["内容"], /1個多く売れました/);
  assert.match(L.notifyText(result, "2026-11-28 09:00"), /⚠ 売り越しの可能性 1件/);
  assert.equal(L.notifyText(L.sync(result.world, true), "x"), "");
});

test("履歴の絞り込み(種類・店・言葉)", () => {
  const rows = [
    { "日時": "1", SKU: "A-1", "商品名": "豆", "店舗": "A店", "理由": L.REASON_SOLD },
    { "日時": "2", SKU: "B-1", "商品名": "茶", "店舗": "B店", "理由": L.REASON_ADDED },
    { "日時": "3", SKU: "A-1", "商品名": "豆", "店舗": "B店", "理由": L.REASON_FIRST },
  ];
  assert.equal(L.filterChanges(rows, { kind: "sold" }).length, 1);
  assert.equal(L.filterChanges(rows, { store: "B店" }).length, 2);
  assert.equal(L.filterChanges(rows, { kind: "all", store: "B店", text: "a-1" }).length, 1);
  assert.deepEqual(L.kindCounts(rows), { all: 3, sold: 1, added: 1, first: 1, fix: 0 });
});

test("日時に30分を足す(日をまたぐ)", () => {
  assert.equal(L.addMinutes("2026-11-28 08:30", 30), "2026-11-28 09:00");
  assert.equal(L.addMinutes("2026-11-30 23:45", 30), "2026-12-01 00:15");
  assert.equal(L.shortStamp("2026-11-28 08:30"), "11/28 08:30");
});

test("公開しているサンプルデータで、表・店のまとめ・冒頭の文が作れる", () => {
  const status = JSON.parse(fs.readFileSync(path.join(__dirname, "../../docs/data/status.json"), "utf8"));
  const counts = L.skuCounts(status.skus);
  assert.equal(counts.all, 12);
  assert.equal(counts.unlinked, 2);
  assert.equal(counts.out, 2);
  const stores = L.storeSummaries(status, []);
  assert.deepEqual(stores.map((s) => s.linked), [12, 11, 11]);
  assert.equal(stores[0].primary, true);
  assert.match(L.headline(status), /12商品を3店舗でそろえています。数のずれはありません。/);
  // サンプルの今の状態は、そろっているはず(同期しても何も変わらない)
  assert.deepEqual(L.sync(L.fromStatus(status), true).plan.changes, []);
});

test("実際の同期が確認のみのときの予定を、履歴の行にする", () => {
  const rows = L.pendingRows({ updated_at: "2026-11-28 08:30", pending: [{ sku: "X", name: "商品X", store: "B店", before: 5, after: 4, reason: L.REASON_SOLD }] });
  assert.deepEqual(rows, [{ "日時": "2026-11-28 08:30", SKU: "X", "商品名": "商品X", "店舗": "B店", "変更前": "5", "変更後": "4", "理由": L.REASON_SOLD, planned: true }]);
  assert.deepEqual(L.pendingRows({}), []);
});

test("初回に基準の店がマイナスなら、ほかの店へ広げず0にそろえて知らせる", () => {
  const plan = L.makePlan(world({ a: { X: -3 }, b: { X: 5 } }));
  assert.deepEqual(flat(plan), [["X", "a", -3, 0], ["X", "b", 5, 0]]);
  assert.deepEqual(plan.oversold, [{ sku: "X", name: "商品X", short: 3 }]);
});

test("CSVで式にならないように付けた ' を、画面では外す", () => {
  assert.equal(L.fromCsv("'=1+1"), "=1+1");
  assert.equal(L.fromCsv("'90s"), "'90s");
  assert.equal(L.fromCsv("-3"), "-3");
});
