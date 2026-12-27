"""店舗をまたいで使う、共通のデータの形とエラー。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class StockItem:
    """ある店舗での、1つの商品(SKU)の在庫。"""

    sku: str
    name: str
    quantity: int
    ref: dict = field(default_factory=dict, compare=False)  # 更新に必要な、その店舗での番号など


class StoreError(RuntimeError):
    """店舗のAPIが失敗した(読み取り・書き込みのどちらでも)。"""


class StaleError(StoreError):
    """読み取ってから書き込むまでの間に、在庫が動いていた。次の回に持ち越す。"""


class UnknownResultError(RuntimeError):
    """書き込みの返事に結果が入っておらず、書けたかどうか分からない。読み直して確かめる。"""


class Store(Protocol):
    """店舗ごとの違いを吸収する窓口。新しいモールに対応するときは、これと同じ形のものを足す。"""

    id: str
    name: str

    def list_stock(self) -> dict[str, StockItem]:
        """在庫を管理している商品を、SKU → 在庫 の形で返す。"""

    def set_stock(self, item: StockItem, quantity: int) -> None:
        """在庫数を書きかえる。item.quantity は、読み取ったときの在庫数。"""
