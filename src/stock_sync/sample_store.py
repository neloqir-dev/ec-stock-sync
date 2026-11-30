"""APIの登録なしで動かすための、架空の店舗。

店舗の在庫を1つのJSONファイルで表し、本物の店舗と同じ窓口(list_stock / set_stock)で読み書きする。
商品名・店舗名・在庫数はすべて作りもので、実在のものとは関係ありません。
"""

from __future__ import annotations

import json
import random
from pathlib import Path

from .models import StaleError, StockItem

STORES = [
    ("shop-a", "【サンプル】Shopifyの店"),
    ("shop-b", "【サンプル】BASEの店"),
    ("shop-c", "【サンプル】Shopifyの2号店"),
]
PRIMARY = "shop-a"

# (SKU, 商品名, 最初の在庫数)
PRODUCTS = [
    ("CF-BLEND-1KG", "【サンプル】コーヒー豆 ブレンド 1kg", 24),
    ("CF-DECAF-500", "【サンプル】コーヒー豆 デカフェ 500g", 12),
    ("CF-DRIP-50", "【サンプル】ドリップバッグ 50個入", 30),
    ("TE-GREEN-100", "【サンプル】緑茶 ティーバッグ 100個入", 18),
    ("TE-BLACK-100", "【サンプル】紅茶 ティーバッグ 100個入", 15),
    ("GD-MUG-WH", "【サンプル】マグカップ 白", 8),
    ("GD-MUG-BK", "【サンプル】マグカップ 黒", 6),
    ("GD-FILTER-100", "【サンプル】ペーパーフィルター 100枚", 40),
    ("GD-MILL-01", "【サンプル】手挽きミル", 4),
    ("GF-SET-A", "【サンプル】ギフトセット A", 5),
    ("GF-SET-B", "【サンプル】ギフトセット B", 3),
    ("GD-SCALE-01", "【サンプル】コーヒースケール", 7),
]
NOT_IN_STORE = {"shop-b": {"GD-SCALE-01"}, "shop-c": {"GF-SET-B"}}  # 「未登録の商品」の例


class SampleStore:
    def __init__(self, store_id: str, name: str, path: str | Path):
        self.id = store_id
        self.name = name
        self.path = Path(path)

    def _read(self) -> dict:
        return json.loads(self.path.read_text(encoding="utf-8"))

    def _write(self, data: dict) -> None:
        self.path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")

    def list_stock(self) -> dict[str, StockItem]:
        return {
            sku: StockItem(sku, entry["name"], entry["quantity"])
            for sku, entry in self._read()["items"].items()
        }

    def set_stock(self, item: StockItem, quantity: int) -> None:
        data = self._read()
        if data["items"][item.sku]["quantity"] != item.quantity:
            raise StaleError(f"{self.name}: {item.sku} の在庫が同時に動いたため、次の回に持ち越します")
        data["items"][item.sku]["quantity"] = quantity
        self._write(data)

    def sell(self, sku: str, count: int) -> int:
        """お客様が買った、という動きを再現する。実際に売れた数を返す。"""
        data = self._read()
        entry = data["items"].get(sku)
        if entry is None:
            return 0
        sold = min(count, entry["quantity"])
        entry["quantity"] -= sold
        self._write(data)
        return sold

    def add(self, sku: str, count: int) -> None:
        """入荷して在庫を足した、という動きを再現する。"""
        data = self._read()
        if sku in data["items"]:
            data["items"][sku]["quantity"] += count
            self._write(data)


def create_stores(folder: str | Path) -> list[SampleStore]:
    """架空の店舗を用意する。すでにファイルがあれば、その続きから使う。"""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stores = []
    for store_id, name in STORES:
        path = folder / f"{store_id}.json"
        if not path.exists():
            items = {
                sku: {"name": product_name, "quantity": quantity}
                for sku, product_name, quantity in PRODUCTS
                if sku not in NOT_IN_STORE.get(store_id, set())
            }
            path.write_text(json.dumps({"name": name, "items": items}, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        stores.append(SampleStore(store_id, name, path))
    return stores


def simulate_orders(stores: list[SampleStore], seed: str, skip: frozenset[str] = frozenset()) -> None:
    """前回の同期から今回までの間に、各店舗で少し売れた、という状況を作る。"""
    rng = random.Random(seed)
    for store in stores:
        for sku, _, quantity in PRODUCTS:
            # 在庫を多く持つ商品ほど、よく売れる商品とみなす
            if sku not in skip and rng.random() < 0.004 + quantity * 0.0009:
                store.sell(sku, 1)
    if rng.random() < 0.03:  # ときどき入荷がある(基準の店舗で在庫を足す)
        sku, _, quantity = rng.choice(PRODUCTS)
        if sku not in skip:
            stores[0].add(sku, quantity // 2 + 1)
