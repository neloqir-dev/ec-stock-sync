"""在庫をそろえる計算。

考え方:
  ・全店舗で共有する在庫数(共有在庫)を1つ持つ。
  ・前回そろえたときの在庫数を覚えておき、今回との差を「その店舗で売れた数(または足した数)」とみなす。
  ・共有在庫 = 前回の共有在庫 + 各店舗の差の合計。これを全店舗に書き込む。

例: 共有在庫10で、A店で2個、B店で1個売れた → 新しい共有在庫は7。A店は8→7、B店は9→7に直す。

このファイルは計算だけを行い、店舗への通信はしない(テストしやすくするため)。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import StockItem

REASON_FIRST = "初回(基準の店舗に合わせる)"
REASON_SOLD = "ほかの店舗で売れた分を反映"
REASON_ADDED = "入荷・在庫の追加を反映"
REASON_FIX = "ずれの修正"

NOTE_OK = "そろっています"
NOTE_UNREGISTERED = "未登録の店舗あり"
NOTE_OVERSOLD = "売り越しの可能性"
NOTE_NO_BASE = "基準の店舗に未登録"
NOTE_OUT = "在庫切れ"


@dataclass(frozen=True)
class Change:
    sku: str
    name: str
    store_id: str
    before: int
    after: int
    reason: str
    item: StockItem = field(compare=False, repr=False, default=None)


@dataclass
class SkuStatus:
    sku: str
    name: str
    shared: int | None  # None は、まだ共有在庫を決められない商品
    quantities: dict[str, int | None]  # 店舗ID → そろえた後の在庫数(未登録は None)
    note: str = NOTE_OK


@dataclass
class Plan:
    changes: list[Change] = field(default_factory=list)
    statuses: list[SkuStatus] = field(default_factory=list)
    oversold: list[tuple[str, str, int]] = field(default_factory=list)  # (SKU, 商品名, 足りない数)
    unregistered: list[tuple[str, str, str]] = field(default_factory=list)  # (SKU, 商品名, 店舗ID)
    # (SKU, 商品名, 増えた数の説明)。同じ入荷を2つの店に入れた疑いがある商品
    double_added: list[tuple[str, str, str]] = field(default_factory=list)
    state: dict = field(default_factory=dict)

    @property
    def changed_skus(self) -> set[str]:
        return {change.sku for change in self.changes}


class SafetyStop(RuntimeError):
    """変更が多すぎるなど、そのまま書き込むと危ないと判断して止めた。"""


def was_written(before: int, after: int, now: int) -> bool:
    """結果の分からない書き込み(before → after)が、できていたかどうかを、今の在庫数から見分ける。

    在庫は、売れて減ることがほとんどなので、「できていた・できていない」のうち、
    入荷を考えなくても説明がつくほうを選ぶ。どちらでも説明がつくときは「できていた」とみなす。
    """
    return now <= after if after < before else now > before


def baseline(previous: dict, store_id: str, now: int) -> int:
    """差を数えるときの、もとの在庫数。結果の分からない書き込みが残っていれば、ここで見分ける。"""
    before = previous["stores"][store_id]
    after = previous.get("writing", {}).get(store_id)
    if after is None:
        return before
    return after if was_written(before, after, now) else before


def make_plan(stocks: dict[str, dict[str, StockItem]], state: dict, primary: str) -> Plan:
    """各店舗の今の在庫(stocks)と、前回の記録(state)から、何をどう書きかえるかを決める。"""
    plan = Plan()
    previous_skus = state.get("skus", {})
    all_skus = sorted({sku for stock in stocks.values() for sku in stock})

    for sku in all_skus:
        present = {store_id: stock[sku] for store_id, stock in stocks.items() if sku in stock}
        name = (present.get(primary) or next(iter(present.values()))).name
        for store_id in stocks:
            if store_id not in present:
                plan.unregistered.append((sku, name, store_id))

        previous = previous_skus.get(sku)
        oversold = False
        if previous is None:
            if primary not in present:
                # 何に合わせればよいか分からないので、書きかえずに知らせるだけにする
                plan.statuses.append(
                    SkuStatus(sku, name, None, {s: (present[s].quantity if s in present else None) for s in stocks}, NOTE_NO_BASE)
                )
                continue
            shared = present[primary].quantity
            reason = REASON_FIRST
        else:
            # 前回からの差。マイナスは売れた数、プラスは足した数。初めて見つかった店舗は差を数えない
            deltas = [
                item.quantity - baseline(previous, store_id, item.quantity)
                for store_id, item in present.items()
                if store_id in previous.get("stores", {})
            ]
            delta = sum(deltas)
            added = [d for d in deltas if d > 0]
            if len(added) > 1:
                # 別々の入荷かもしれないので足し算はそのまま行い、人に確かめてもらう
                plan.double_added.append((sku, name, "、".join(f"+{d}" for d in added)))
            shared = previous["shared"] + delta
            reason = REASON_SOLD if delta < 0 else REASON_ADDED if delta > 0 else REASON_FIX

        if shared < 0:
            # マイナスの数は、ほかの店に広げない(初回に基準の店がマイナスの場合も同じ)
            plan.oversold.append((sku, name, -shared))
            oversold = True
            shared = 0

        for store_id, item in present.items():
            if item.quantity != shared:
                plan.changes.append(Change(sku, name, store_id, item.quantity, shared, reason, item))

        note = (
            NOTE_OVERSOLD if oversold
            else NOTE_UNREGISTERED if len(present) < len(stocks)
            else NOTE_OUT if shared == 0
            else NOTE_OK
        )
        plan.statuses.append(
            SkuStatus(sku, name, shared, {s: (shared if s in present else None) for s in stocks}, note)
        )
        plan.state[sku] = {"shared": shared, "stores": {store_id: shared for store_id in present}}

    return plan


def check_safety(plan: Plan, state: dict, *, max_ratio: float = 0.5, min_count: int = 10) -> None:
    """一度に書きかえる商品が多すぎたら止める(APIの不調で在庫が0に見えた、などの事故を防ぐ)。"""
    total = len(plan.statuses)
    changed = len(plan.changed_skus)
    limit = max(min_count, int(total * max_ratio))
    if changed <= limit:
        return
    if not state.get("skus"):
        raise SafetyStop(
            f"初回の同期で {changed} 商品の在庫を書きかえることになります。"
            "内容を確認のうえ、--allow-large を付けて(GitHubでは「多くの変更を許す」を選んで)実行してください"
        )
    raise SafetyStop(
        f"{total} 商品のうち {changed} 商品の在庫が一度に変わろうとしています。"
        "店舗側の異常の可能性があるため、書き込みを止めました。"
        "正しい変更なら、--allow-large を付けて(GitHubでは「多くの変更を許す」を選んで)実行してください"
    )


def settle(plan: Plan, not_applied: list[Change], unknown: list[Change] = ()) -> dict:
    """書き込めなかった分を反映して、次回のための記録を作る。

    書き込めなかった店舗は「今の在庫数のまま」と記録する。こうしておくと、次の回で
    もう一度そろえ直される(売れた数を二重に引いてしまうこともない)。

    unknown は、書けたかどうかが分からない分(これから書く分や、返事が届かなかった分)。
    書く前の数(stores)と、書こうとした数(writing)の両方を残し、次に読んだときに見分ける。
    """
    state = {sku: {"shared": entry["shared"], "stores": dict(entry["stores"])} for sku, entry in plan.state.items()}
    for change in not_applied:
        state[change.sku]["stores"][change.store_id] = change.before
    for change in unknown:
        state[change.sku]["stores"][change.store_id] = change.before
        state[change.sku].setdefault("writing", {})[change.store_id] = change.after
    return {"skus": state}
