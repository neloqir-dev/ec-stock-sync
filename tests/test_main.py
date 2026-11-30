import csv
import json
import urllib.error

import pytest

from stock_sync import main as app
from stock_sync import sample_store
from stock_sync.config import ConfigError, build_stores, load_settings, parse_settings
from stock_sync.models import StaleError, StockItem, StoreError
from stock_sync.notify import build_message, send
from stock_sync.sync import make_plan


def run(tmp_path, *extra, now="2026-11-27 09:00"):
    return app.main([
        "--source", "sample", "--data-dir", str(tmp_path / "data"), "--state", str(tmp_path / "state" / "state.json"),
        "--now", now, "--quiet", "--no-orders", *extra,
    ])


def stores_of(tmp_path):
    return sample_store.create_stores(tmp_path / "state" / "sample_stores")


def status_of(tmp_path):
    return json.loads((tmp_path / "data" / "status.json").read_text(encoding="utf-8"))


def rows(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def quantities(tmp_path, sku):
    return [store.list_stock().get(sku, StockItem(sku, "", -1)).quantity for store in stores_of(tmp_path)]


def test_check_only_run_writes_nothing_to_the_stores(tmp_path):
    stores = stores_of(tmp_path)
    stores[1].sell("CF-BLEND-1KG", 2)
    assert run(tmp_path) == 0

    assert quantities(tmp_path, "CF-BLEND-1KG") == [24, 22, 24]  # 在庫はそのまま
    status = status_of(tmp_path)
    assert status["applied"] is False
    assert [(p["store"], p["before"], p["after"]) for p in status["pending"]] == [("【サンプル】BASEの店", 22, 24)]
    assert not (tmp_path / "state" / "state.json").exists()
    assert not (tmp_path / "data" / "changes.csv").exists()


def test_apply_propagates_sales_to_every_store(tmp_path):
    stores = stores_of(tmp_path)
    assert run(tmp_path, "--apply") == 0  # 1回目: 基準の記録を作る
    stores[0].sell("CF-BLEND-1KG", 2)
    stores[2].sell("CF-BLEND-1KG", 1)
    assert run(tmp_path, "--apply", now="2026-11-27 09:30") == 0

    assert quantities(tmp_path, "CF-BLEND-1KG") == [21, 21, 21]
    changes = rows(tmp_path / "data" / "changes.csv")
    assert [(c["店舗"], c["変更前"], c["変更後"]) for c in changes] == [
        ("【サンプル】Shopifyの店", "22", "21"),
        ("【サンプル】BASEの店", "24", "21"),
        ("【サンプル】Shopifyの2号店", "23", "21"),
    ]
    assert all(c["日時"] == "2026-11-27 09:30" and c["理由"] == "ほかの店舗で売れた分を反映" for c in changes)
    status = status_of(tmp_path)
    assert status["pending"] == [] and len(status["last_changes"]) == 3


def test_running_again_without_sales_changes_nothing(tmp_path):
    run(tmp_path, "--apply")
    before = (tmp_path / "state" / "state.json").read_text(encoding="utf-8")
    assert run(tmp_path, "--apply", now="2026-11-27 09:30") == 0
    assert (tmp_path / "state" / "state.json").read_text(encoding="utf-8") == before
    assert not (tmp_path / "data" / "changes.csv").exists()


def test_overselling_is_recorded_as_an_alert(tmp_path):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].sell("GF-SET-B", 3)  # 残り3個を、2つの店舗で合計4個売った
    stores[1].sell("GF-SET-B", 1)
    run(tmp_path, "--apply", now="2026-11-27 09:30")

    alerts = rows(tmp_path / "data" / "alerts.csv")
    assert [(a["種類"], a["SKU"]) for a in alerts] == [("売り越しの可能性", "GF-SET-B")]
    assert "1個多く" in alerts[0]["内容"]
    assert status_of(tmp_path)["oversold"] == [{"sku": "GF-SET-B", "name": "【サンプル】ギフトセット B", "short": 1}]
    assert quantities(tmp_path, "GF-SET-B")[:2] == [0, 0]


def test_unregistered_products_are_listed(tmp_path):
    run(tmp_path, "--apply")
    unregistered = {(u["sku"], u["store"]) for u in status_of(tmp_path)["unregistered"]}
    assert unregistered == {("GD-SCALE-01", "【サンプル】BASEの店"), ("GF-SET-B", "【サンプル】Shopifyの2号店")}


def test_large_first_sync_is_stopped_until_allowed(tmp_path, monkeypatch):
    stores = stores_of(tmp_path)
    for sku, _, _ in sample_store.PRODUCTS:
        stores[1].sell(sku, 1)  # 全商品がずれている状態
    assert run(tmp_path, "--apply") == 1
    assert "初回の同期" in status_of(tmp_path)["stopped"]
    assert quantities(tmp_path, "CF-BLEND-1KG") == [24, 23, 24]  # 書きかえていない

    assert run(tmp_path, "--apply", "--allow-large") == 0
    assert quantities(tmp_path, "CF-BLEND-1KG") == [24, 24, 24]
    assert status_of(tmp_path)["stopped"] == ""


def test_unreadable_store_stops_the_whole_sync(tmp_path, monkeypatch):
    stores_of(tmp_path)[1].sell("CF-BLEND-1KG", 2)

    def broken(self):
        if self.id == "shop-c":
            raise StoreError("Shopifyの2号店: APIがエラーを返しました(HTTP 500)")
        return original(self)

    original = sample_store.SampleStore.list_stock
    monkeypatch.setattr(sample_store.SampleStore, "list_stock", broken)
    assert run(tmp_path, "--apply") == 1

    monkeypatch.setattr(sample_store.SampleStore, "list_stock", original)
    assert quantities(tmp_path, "CF-BLEND-1KG") == [24, 22, 24]  # どの店舗も書きかえていない
    assert "在庫を読めなかったため" in status_of(tmp_path)["stopped"]


class RecordingStore:
    def __init__(self, store_id, failures=None):
        self.id, self.name, self.failures, self.written = store_id, store_id, failures or {}, []

    def set_stock(self, item, quantity):
        if item.sku in self.failures:
            raise self.failures[item.sku]
        self.written.append((item.sku, quantity))


def test_apply_changes_keeps_going_and_sorts_out_the_results():
    stocks = {
        "a": {sku: StockItem(sku, sku, 5) for sku in ("X", "Y", "Z")},
        "b": {sku: StockItem(sku, sku, 9) for sku in ("X", "Y", "Z")},
    }
    plan = make_plan(stocks, {}, "a")
    store_b = RecordingStore("b", {
        "X": StaleError("同時に動いた"),
        "Y": urllib.error.HTTPError("https://x", 500, "error", None, None),
    })
    waits = []
    done, carried, failed = app.apply_changes(plan, {"a": RecordingStore("a"), "b": store_b}, sleep=waits.append)

    assert [c.sku for c in done] == ["Z"]
    assert [c.sku for c in carried] == ["X"]  # 同時に在庫が動いた分は、次の回に持ち越す
    assert [(c.sku, reason) for c, reason in failed] == [("Y", "HTTP 500")]
    assert store_b.written == [("Z", 5)]
    assert waits == [app.REQUEST_INTERVAL_SECONDS] * 2


def test_sample_trial_with_simulated_orders_keeps_stores_in_sync(tmp_path):
    base = ["--source", "sample", "--data-dir", str(tmp_path / "data"), "--state", str(tmp_path / "state.json"), "--quiet", "--apply"]
    assert app.main(base + ["--allow-large", "--now", "2026-11-27 09:00"]) == 0
    for hour in range(10, 20):
        assert app.main(base + ["--now", f"2026-11-27 {hour}:00"]) == 0
    for item in status_of(tmp_path)["skus"]:
        present = [q for q in item["quantities"].values() if q is not None]
        assert len(set(present)) == 1, item  # 同期のあとは、全店舗で同じ数になっている


def test_published_demo_data_is_consistent():
    status = json.loads(open("docs/data/status.json", encoding="utf-8").read())
    assert status["mode"] == "sample" and status["applied"] is True
    for item in status["skus"]:
        assert len({q for q in item["quantities"].values() if q is not None}) == 1
    assert rows("docs/data/alerts.csv")[0]["種類"] == "売り越しの可能性"
    assert len(rows("docs/data/changes.csv")) > 50


def test_notification_message():
    assert build_message("2026-11-27 09:30") is None
    message = build_message(
        "2026-11-27 09:30",
        oversold=["ギフトセット(GF-SET-B): 1個不足。注文の確認が必要です"],
        unregistered=["スケール(GD-SCALE-01)→ BASE店"],
        failed=["BASE店 コーヒー豆(CF-1): HTTP 500"],
        site_url="https://example.github.io/x/",
    )
    assert message.splitlines() == [
        "【在庫の同期】2026-11-27 09:30",
        "⚠ 売り越しの可能性 1件",
        "・ギフトセット(GF-SET-B): 1個不足。注文の確認が必要です",
        "✕ 同期できなかった在庫 1件",
        "・BASE店 コーヒー豆(CF-1): HTTP 500",
        "□ 登録されていない商品 1件",
        "・スケール(GD-SCALE-01)→ BASE店",
        "画面: https://example.github.io/x/",
    ]
    assert build_message("x", stopped="変更が多すぎます").splitlines()[1] == "⛔ 同期を止めました: 変更が多すぎます"
    assert "…ほか 2件" in build_message("x", failed=[f"失敗{n}" for n in range(12)])
    assert send("本文") == []


def test_repository_config_is_valid_and_secrets_come_from_the_environment(monkeypatch, tmp_path):
    settings = load_settings("config/stores.toml")
    assert settings.primary == settings.stores[0].id
    assert {spec.type for spec in settings.stores} == {"shopify", "base"}

    for name in ("SHOPIFY_CLIENT_ID", "SHOPIFY_CLIENT_SECRET", "BASE_CLIENT_ID", "BASE_CLIENT_SECRET", "BASE_REFRESH_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ConfigError, match="SHOPIFY_CLIENT_ID"):
        build_stores(settings, tmp_path / "token.json")

    for name in ("SHOPIFY_CLIENT_ID", "SHOPIFY_CLIENT_SECRET", "BASE_CLIENT_ID", "BASE_CLIENT_SECRET", "BASE_REFRESH_TOKEN"):
        monkeypatch.setenv(name, "value")
    assert [store.id for store in build_stores(settings, tmp_path / "token.json")] == [s.id for s in settings.stores]


@pytest.mark.parametrize(
    "data, expected",
    [
        ({"stores": [{"id": "a", "name": "A", "type": "shopify", "shop": "a.myshopify.com"}]}, "2つ以上"),
        ({"primary": "a", "stores": [
            {"id": "a", "name": "A", "type": "shopify", "shop": "a.myshopify.com"},
            {"id": "a", "name": "B", "type": "shopify", "shop": "b.myshopify.com"}]}, "重複"),
        ({"primary": "a", "stores": [
            {"id": "a", "name": "A", "type": "shopify", "shop": "https://a.example.com"},
            {"id": "b", "name": "B", "type": "shopify", "shop": "b.myshopify.com"}]}, "myshopify"),
        ({"primary": "a", "stores": [
            {"id": "a", "name": "A", "type": "shopify", "shop": "a.myshopify.com"},
            {"id": "b", "name": "B", "type": "base"}]}, "redirect_uri"),
        ({"primary": "a", "stores": [
            {"id": "a", "name": "A", "type": "shopify", "shop": "a.myshopify.com"},
            {"id": "b", "name": "B", "type": "rakuten"}]}, "type"),
        ({"primary": "x", "stores": [
            {"id": "a", "name": "A", "type": "shopify", "shop": "a.myshopify.com"},
            {"id": "b", "name": "B", "type": "shopify", "shop": "b.myshopify.com"}]}, "primary"),
    ],
)
def test_invalid_settings_are_rejected(data, expected):
    with pytest.raises(ConfigError, match=expected):
        parse_settings(data)
