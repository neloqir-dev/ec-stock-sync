import pytest

from stock_sync.models import StockItem
from stock_sync.sync import (
    NOTE_NO_BASE,
    NOTE_OK,
    NOTE_OUT,
    NOTE_OVERSOLD,
    NOTE_UNREGISTERED,
    REASON_ADDED,
    REASON_FIRST,
    REASON_FIX,
    REASON_SOLD,
    SafetyStop,
    check_safety,
    make_plan,
    settle,
)


def stocks(**stores):
    """stocks(a={"X": 5}, b={"X": 4}) のように、店舗ごとの在庫を短く書くための部品。"""
    return {
        store_id: {sku: StockItem(sku, f"商品{sku}", quantity) for sku, quantity in items.items()}
        for store_id, items in stores.items()
    }


def state(**skus):
    """state(X=(10, {"a": 10, "b": 10})) → 前回の記録。"""
    return {"skus": {sku: {"shared": shared, "stores": dict(per_store)} for sku, (shared, per_store) in skus.items()}}


def changes(plan):
    return [(c.sku, c.store_id, c.before, c.after) for c in plan.changes]


def test_first_run_aligns_everything_to_the_primary_store():
    plan = make_plan(stocks(a={"X": 10}, b={"X": 7}, c={"X": 12}), {}, "a")
    assert changes(plan) == [("X", "b", 7, 10), ("X", "c", 12, 10)]
    assert {c.reason for c in plan.changes} == {REASON_FIRST}
    assert plan.state == {"X": {"shared": 10, "stores": {"a": 10, "b": 10, "c": 10}}}


def test_sales_in_several_stores_are_added_up():
    # 共有在庫10。A店で2個、B店で1個売れた → 7個にそろえる
    plan = make_plan(stocks(a={"X": 8}, b={"X": 9}, c={"X": 10}), state(X=(10, {"a": 10, "b": 10, "c": 10})), "a")
    assert changes(plan) == [("X", "a", 8, 7), ("X", "b", 9, 7), ("X", "c", 10, 7)]
    assert {c.reason for c in plan.changes} == {REASON_SOLD}
    assert plan.statuses[0].shared == 7
    assert plan.statuses[0].note == NOTE_OK


def test_nothing_changes_when_stock_did_not_move():
    plan = make_plan(stocks(a={"X": 5}, b={"X": 5}), state(X=(5, {"a": 5, "b": 5})), "a")
    assert plan.changes == []
    assert plan.state["X"] == {"shared": 5, "stores": {"a": 5, "b": 5}}


def test_restock_in_one_store_is_spread_to_the_others():
    plan = make_plan(stocks(a={"X": 25}, b={"X": 5}), state(X=(5, {"a": 5, "b": 5})), "a")
    assert changes(plan) == [("X", "b", 5, 25)]
    assert plan.changes[0].reason == REASON_ADDED


def test_sale_and_restock_at_the_same_time():
    # A店で20個入荷、B店で2個売れた → 5 + 20 - 2 = 23
    plan = make_plan(stocks(a={"X": 25}, b={"X": 3}), state(X=(5, {"a": 5, "b": 5})), "a")
    assert changes(plan) == [("X", "a", 25, 23), ("X", "b", 3, 23)]


def test_overselling_is_reported_and_stock_becomes_zero():
    # 残り2個のところ、A店で2個、B店で1個売れた → 1個足りない
    plan = make_plan(stocks(a={"X": 0}, b={"X": 1}, c={"X": 2}), state(X=(2, {"a": 2, "b": 2, "c": 2})), "a")
    assert plan.oversold == [("X", "商品X", 1)]
    assert changes(plan) == [("X", "b", 1, 0), ("X", "c", 2, 0)]
    assert plan.statuses[0].note == NOTE_OVERSOLD
    assert plan.state["X"]["shared"] == 0


def test_sold_out_is_marked():
    plan = make_plan(stocks(a={"X": 0}, b={"X": 1}), state(X=(1, {"a": 1, "b": 1})), "a")
    assert plan.statuses[0].note == NOTE_OUT
    assert plan.oversold == []


def test_product_missing_in_a_store_is_reported_but_others_stay_in_sync():
    plan = make_plan(stocks(a={"X": 4}, b={"X": 5}, c={}), state(X=(5, {"a": 5, "b": 5})), "a")
    assert plan.unregistered == [("X", "商品X", "c")]
    assert changes(plan) == [("X", "b", 5, 4)]
    assert plan.statuses[0].quantities == {"a": 4, "b": 4, "c": None}
    assert plan.statuses[0].note == NOTE_UNREGISTERED


def test_new_product_missing_in_the_primary_store_is_left_untouched():
    plan = make_plan(stocks(a={}, b={"X": 5}, c={"X": 9}), {}, "a")
    assert plan.changes == []
    assert plan.statuses[0].note == NOTE_NO_BASE
    assert plan.statuses[0].shared is None
    assert "X" not in plan.state


def test_store_that_newly_lists_a_product_does_not_count_as_a_sale():
    # C店に後から登録された商品。C店の在庫数は差として数えず、共有在庫に合わせる
    plan = make_plan(stocks(a={"X": 5}, b={"X": 5}, c={"X": 99}), state(X=(5, {"a": 5, "b": 5})), "a")
    assert changes(plan) == [("X", "c", 99, 5)]
    assert plan.changes[0].reason == REASON_FIX


def test_failed_write_is_retried_next_time_without_double_counting():
    previous = state(X=(10, {"a": 10, "b": 10}))
    plan = make_plan(stocks(a={"X": 8}, b={"X": 10}), previous, "a")
    assert changes(plan) == [("X", "b", 10, 8)]

    # B店への書き込みが失敗した → B店は「10個のまま」と記録する
    after_failure = settle(plan, plan.changes)
    assert after_failure == state(X=(8, {"a": 8, "b": 10}))

    # 次の回。B店は10個のまま、新しい売上もない → もう一度8個にそろえる(2個を二重に引かない)
    retry = make_plan(stocks(a={"X": 8}, b={"X": 10}), after_failure, "a")
    assert changes(retry) == [("X", "b", 10, 8)]
    assert retry.statuses[0].shared == 8


def test_sale_during_a_failed_write_is_still_counted():
    plan = make_plan(stocks(a={"X": 8}, b={"X": 10}), state(X=(10, {"a": 10, "b": 10})), "a")
    after_failure = settle(plan, plan.changes)
    # 書き込みに失敗している間に、B店でさらに1個売れた(10 → 9)
    retry = make_plan(stocks(a={"X": 8}, b={"X": 9}), after_failure, "a")
    assert retry.statuses[0].shared == 7
    assert changes(retry) == [("X", "a", 8, 7), ("X", "b", 9, 7)]


def test_settle_without_failures_keeps_the_planned_state():
    plan = make_plan(stocks(a={"X": 8}, b={"X": 10}), state(X=(10, {"a": 10, "b": 10})), "a")
    assert settle(plan, []) == state(X=(8, {"a": 8, "b": 8}))


def test_products_removed_from_every_store_are_forgotten():
    plan = make_plan(stocks(a={"Y": 1}, b={"Y": 1}), state(X=(5, {"a": 5, "b": 5}), Y=(1, {"a": 1, "b": 1})), "a")
    assert list(plan.state) == ["Y"]


def many(count, a, b):
    return stocks(a={f"S{n}": a for n in range(count)}, b={f"S{n}": b for n in range(count)})


def test_safety_stop_on_first_run_with_many_changes():
    plan = make_plan(many(20, 5, 9), {}, "a")
    with pytest.raises(SafetyStop, match="初回"):
        check_safety(plan, {})


def test_safety_stop_when_most_products_change_at_once():
    previous = {"skus": {f"S{n}": {"shared": 5, "stores": {"a": 5, "b": 5}} for n in range(20)}}
    plan = make_plan(many(20, 5, 0), previous, "a")  # B店の在庫が、すべて0に見えている
    with pytest.raises(SafetyStop, match="一度に"):
        check_safety(plan, previous)


def test_normal_amount_of_changes_passes_the_safety_check():
    previous = {"skus": {f"S{n}": {"shared": 5, "stores": {"a": 5, "b": 5}} for n in range(20)}}
    current = many(20, 5, 5)
    for n in range(8):
        current["a"][f"S{n}"] = StockItem(f"S{n}", "x", 4)
    check_safety(make_plan(current, previous, "a"), previous)  # 20商品のうち8商品の変更は通る
    check_safety(make_plan(many(8, 5, 9), {}, "a"), {})  # 商品が少ない店では、初回でも止めない


def interrupted(before, after, shared):
    """B店への書き込み(before → after)の結果が分からないまま終わった記録。"""
    return {"skus": {"X": {"shared": shared, "stores": {"a": shared, "b": before}, "writing": {"b": after}}}}


@pytest.mark.parametrize(
    "before, after, now, expected",
    [
        (10, 8, 8, 8),  # 書けていた
        (10, 8, 10, 8),  # 書けていなかった
        (10, 8, 7, 7),  # 書けたあと、1個売れた
        (10, 8, 9, 7),  # 書けないまま、1個売れた
        (5, 25, 25, 25),  # 入荷の反映が書けていた
        (5, 25, 24, 24),  # 入荷の反映が書けたあと、1個売れた
        (5, 25, 4, 24),  # 入荷の反映が書けないまま、1個売れた
    ],
)
def test_unknown_write_is_judged_from_the_stock_read_next_time(before, after, now, expected):
    plan = make_plan(stocks(a={"X": after}, b={"X": now}), interrupted(before, after, after), "a")
    assert plan.statuses[0].shared == expected


def test_known_limit_unwritten_change_followed_by_the_same_number_of_sales():
    # 10 → 8 が書けていないまま、B店で2個売れた。書けていた場合と同じ数なので、見分けられない(READMEの「限界」)
    plan = make_plan(stocks(a={"X": 8}, b={"X": 8}), interrupted(10, 8, 8), "a")
    assert plan.statuses[0].shared == 8  # 正しくは6個


def test_settle_keeps_both_numbers_for_unknown_writes():
    plan = make_plan(stocks(a={"X": 8}, b={"X": 10}), state(X=(10, {"a": 10, "b": 10})), "a")
    assert settle(plan, [], plan.changes) == {"skus": {"X": {"shared": 8, "stores": {"a": 8, "b": 10}, "writing": {"b": 8}}}}


def test_negative_stock_in_the_primary_store_is_not_spread_on_the_first_run():
    plan = make_plan(stocks(a={"X": -3}, b={"X": 5}), {}, "a")
    assert changes(plan) == [("X", "a", -3, 0), ("X", "b", 5, 0)]
    assert plan.oversold == [("X", "商品X", 3)]


def test_restock_in_two_stores_is_flagged():
    previous = state(X=(24, {"a": 24, "b": 24, "c": 24}))
    plan = make_plan(stocks(a={"X": 44}, b={"X": 44}, c={"X": 24}), previous, "a")
    assert plan.double_added == [("X", "商品X", "+20、+20")]
    assert make_plan(stocks(a={"X": 44}, b={"X": 23}, c={"X": 24}), previous, "a").double_added == []
