import csv
import json
import os
import re
import subprocess
import textwrap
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


SKU = "CF-BLEND-1KG"


@pytest.mark.parametrize("writes_before_stop", [0, 1, 2])
def test_stopping_midway_does_not_count_the_sale_twice(tmp_path, monkeypatch, writes_before_stop):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].sell(SKU, 2)
    original = sample_store.SampleStore.set_stock
    count = []

    def killed(self, item, quantity):
        if len(count) == writes_before_stop:
            raise KeyboardInterrupt  # 時間切れなどで、処理ごと止められた
        original(self, item, quantity)
        count.append(self.id)
        if len(count) == 2:
            raise KeyboardInterrupt  # 書けた直後、結果を記録する前に止められた

    monkeypatch.setattr(sample_store.SampleStore, "set_stock", killed)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, "--apply", now="2026-11-27 09:30")
    monkeypatch.setattr(sample_store.SampleStore, "set_stock", original)

    assert run(tmp_path, "--apply", now="2026-11-27 10:00") == 0
    assert quantities(tmp_path, SKU) == [22, 22, 22]


def test_only_the_record_from_before_the_writes_survives(tmp_path):
    # GitHubで、書きかえのあとの保存(push)に失敗した場合。書く前に保存した記録から次の回が始まる
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].sell(SKU, 2)
    state = tmp_path / "state" / "state.json"
    script = tmp_path / "save.sh"
    script.write_text(f"cp '{state}' '{tmp_path}/pushed.json'\n")
    assert run(tmp_path, "--apply", "--before-write", str(script), now="2026-11-27 09:30") == 0
    state.write_text((tmp_path / "pushed.json").read_text(encoding="utf-8"), encoding="utf-8")
    stores[1].sell(SKU, 1)

    assert run(tmp_path, "--apply", now="2026-11-27 10:00") == 0
    assert quantities(tmp_path, SKU) == [21, 21, 21]


def test_nothing_is_written_when_the_record_cannot_be_saved_first(tmp_path):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].sell(SKU, 2)
    before = (tmp_path / "state" / "state.json").read_text(encoding="utf-8")
    script = tmp_path / "save.sh"
    script.write_text("exit 1\n")
    assert run(tmp_path, "--apply", "--before-write", str(script), now="2026-11-27 09:30") == 1
    assert quantities(tmp_path, SKU) == [22, 24, 24]
    assert (tmp_path / "state" / "state.json").read_text(encoding="utf-8") == before
    assert "記録を保存できなかった" in status_of(tmp_path)["stopped"]


@pytest.mark.parametrize("can_reread", [True, False])
def test_lost_reply_does_not_count_the_sale_twice(tmp_path, monkeypatch, can_reread):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].sell(SKU, 2)
    write, read = sample_store.SampleStore.set_stock, sample_store.SampleStore.list_stock
    lost = []

    def no_reply(self, item, quantity):
        write(self, item, quantity)
        if self.id == "shop-b":
            lost.append(quantity)
            raise TimeoutError  # 店は書きかえたのに、返事が届かない

    def reread(self):
        if lost and not can_reread:
            raise TimeoutError
        return read(self)

    monkeypatch.setattr(sample_store.SampleStore, "set_stock", no_reply)
    monkeypatch.setattr(sample_store.SampleStore, "list_stock", reread)
    assert run(tmp_path, "--apply", now="2026-11-27 09:30") == (0 if can_reread else 1)
    monkeypatch.undo()

    assert run(tmp_path, "--apply", now="2026-11-27 10:00") == 0
    assert quantities(tmp_path, SKU) == [22, 22, 22]


def test_overselling_is_still_reported_after_stopping_midway(tmp_path, monkeypatch):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].sell("GF-SET-B", 2)
    stores[1].sell("GF-SET-B", 2)  # 残り3個を、合計4個売った

    def killed(self, item, quantity):
        raise KeyboardInterrupt

    monkeypatch.setattr(sample_store.SampleStore, "set_stock", killed)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path, "--apply", now="2026-11-27 09:30")
    monkeypatch.undo()

    run(tmp_path, "--apply", now="2026-11-27 10:00")
    run(tmp_path, "--apply", now="2026-11-27 10:30")
    alerts = rows(tmp_path / "data" / "alerts.csv")
    assert [(a["日時"], a["SKU"]) for a in alerts] == [("2026-11-27 10:00", "GF-SET-B")]  # 1回だけ知らせる
    assert quantities(tmp_path, "GF-SET-B")[:2] == [0, 0]


def test_store_that_suddenly_has_no_products_stops_the_sync(tmp_path, monkeypatch):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    read = sample_store.SampleStore.list_stock
    monkeypatch.setattr(sample_store.SampleStore, "list_stock", lambda self: {} if self.id == "shop-b" else read(self))
    assert run(tmp_path, "--apply", now="2026-11-27 09:30") == 1
    assert "1件も読めなかった" in status_of(tmp_path)["stopped"]
    monkeypatch.undo()

    stores[1].sell(SKU, 3)  # 読めなかった間に売れた分も、次の回で数える
    assert run(tmp_path, "--apply", now="2026-11-27 10:00") == 0
    assert quantities(tmp_path, SKU) == [21, 21, 21]


class MemoryStore:
    def __init__(self, store_id, quantity, name="本物の商品", broken=False):
        self.id, self.name, self.quantity, self.product, self.broken = store_id, store_id, quantity, name, broken

    def list_stock(self):
        if self.broken:
            raise StoreError("HTTP 401")
        return {"R-1": StockItem("R-1", self.product, self.quantity)}

    def set_stock(self, item, quantity):
        self.quantity = quantity


def run_real(tmp_path, monkeypatch, *stores, now="2026-11-28 09:00"):
    monkeypatch.setattr(app, "build_stores", lambda settings: list(stores))
    monkeypatch.setattr(app.time, "sleep", lambda seconds: None)
    return app.main([
        "--data-dir", str(tmp_path / "data"), "--state", str(tmp_path / "state" / "state.json"),
        "--now", now, "--quiet", "--apply",
    ])


def test_sample_records_are_not_mixed_into_real_ones(tmp_path, monkeypatch):
    stores_of(tmp_path)[1].sell(SKU, 1)
    run(tmp_path, "--apply")
    assert len(rows(tmp_path / "data" / "changes.csv")) == 1

    # 最初の回で店を読めなくても、見本の商品を本物のように出さない
    first, second = MemoryStore("shopify-main", 5), MemoryStore("base-main", 3, broken=True)
    assert run_real(tmp_path, monkeypatch, first, second) == 1
    assert "skus" not in status_of(tmp_path)
    second.broken = False
    assert run_real(tmp_path, monkeypatch, first, second, now="2026-11-28 09:30") == 0
    assert [r["商品名"] for r in rows(tmp_path / "data" / "changes.csv")] == ["本物の商品"]

    # 反対に、本物の記録がある場所へ見本を書こうとしたら、何もせずに止める
    before = (tmp_path / "data" / "changes.csv").read_bytes()
    assert run(tmp_path, "--apply") == 1
    assert (tmp_path / "data" / "changes.csv").read_bytes() == before
    assert status_of(tmp_path)["mode"] == "real"


def test_text_that_looks_like_a_formula_is_not_executable_in_csv(tmp_path, monkeypatch):
    run_real(tmp_path, monkeypatch, MemoryStore("shopify-main", 5, "=1+1"), MemoryStore("base-main", 3, "=1+1"))
    assert rows(tmp_path / "data" / "changes.csv")[0]["商品名"] == "'=1+1"
    assert [app.csv_safe(v) for v in ("-200", "+3", "-", "@a", "\tx", "普通", "")] == ["-200", "+3", "'-", "'@a", "'\tx", "普通", ""]


def test_same_oversell_is_notified_once_while_checking_only(tmp_path, monkeypatch):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].sell("GF-SET-B", 3)
    stores[1].sell("GF-SET-B", 1)
    sent = []
    monkeypatch.setattr(app.notify, "send", lambda text, **options: sent.append(text) or [])

    def check(now):
        return app.main(["--source", "sample", "--data-dir", str(tmp_path / "data"),
                         "--state", str(tmp_path / "state" / "state.json"), "--now", now, "--no-orders"])

    for minute in ("30", "40", "50"):
        check(f"2026-11-27 09:{minute}")
    assert len(sent) == 1
    stores[1].sell("GF-SET-B", 1)  # 足りない数が増えたら、もう一度知らせる
    check("2026-11-27 10:00")
    assert len(sent) == 2 and "2個不足" in sent[1]


def test_restock_in_two_stores_is_reported_once(tmp_path):
    stores = stores_of(tmp_path)
    run(tmp_path, "--apply")
    stores[0].add(SKU, 20)
    stores[1].add(SKU, 20)
    run(tmp_path, "--apply", now="2026-11-27 09:30")
    run(tmp_path, "--apply", now="2026-11-27 10:00")
    alerts = rows(tmp_path / "data" / "alerts.csv")
    assert [(a["種類"], a["SKU"]) for a in alerts] == [("入荷の二重入力の可能性", SKU)]
    assert "+20、+20" in alerts[0]["内容"]


TWO_BASE = {"primary": "a", "stores": [
    {"id": "a", "name": "A", "type": "base", "redirect_uri": "https://example.com/"},
    {"id": "b", "name": "B", "type": "base", "redirect_uri": "https://example.com/", "refresh_token_env": "BASE2_REFRESH_TOKEN"}]}


def test_refresh_tokens_of_every_base_store_are_saved(tmp_path):
    from stock_sync.base import TokenStore
    from stock_sync.save_tokens import save_tokens

    tokens, saved = TokenStore(tmp_path / "token.json"), {}
    tokens.save("a", "T1")
    tokens.save("b", "T2")
    assert save_tokens(parse_settings(TWO_BASE), tokens, saved.__setitem__) == 2
    assert saved == {"BASE_REFRESH_TOKEN": "T1", "BASE2_REFRESH_TOKEN": "T2"}

    same = {**TWO_BASE, "stores": [TWO_BASE["stores"][0], {**TWO_BASE["stores"][0], "id": "b"}]}
    with pytest.raises(ConfigError, match="refresh_token_env"):
        parse_settings(same)


def test_workflow_passes_every_name_used_in_the_config_examples():
    workflow = open(".github/workflows/sync.yml", encoding="utf-8").read()
    for name in re.findall(r'_env = "(\w+)"', open("config/stores.toml", encoding="utf-8").read()):
        assert f"{name}: ${{{{ secrets.{name} }}}}" in workflow, name


@pytest.mark.parametrize("apply, large, expected", [
    ("", "", ""),
    ("on", "", "--apply --before-write scripts/save_state.sh"),
    ("on", "true", "--apply --before-write scripts/save_state.sh --allow-large"),
    ("on", "false", "--apply --before-write scripts/save_state.sh"),
])
def test_workflow_can_allow_a_large_change(apply, large, expected):
    workflow = open(".github/workflows/sync.yml", encoding="utf-8").read()
    assert "ALLOW_LARGE: ${{ inputs.allow_large }}" in workflow
    script = workflow.split("- name: 在庫をそろえる")[1].split("run: |\n")[1].split("\n\n")[0]
    result = subprocess.run(
        ["bash", "-ec", 'python() { shift 2; echo "$*"; }\n' + textwrap.dedent(script)],
        env={**os.environ, "SYNC_APPLY": apply, "ALLOW_LARGE": large}, capture_output=True, text=True, check=True,
    )
    assert result.stdout.strip() == expected
