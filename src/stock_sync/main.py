"""定期実行の入口:各店舗の在庫を読む → そろえる数を計算 → 書き込む → 記録と通知。

使い方:
    python -m stock_sync.main                 # 確認のみ(何も書きかえない)
    python -m stock_sync.main --apply         # 実際に在庫を書きかえる
    python -m stock_sync.main --source sample --data-dir trial --state trial/state.json --apply --allow-large
"""

from __future__ import annotations

import argparse
import csv
import dataclasses
import json
import logging
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import notify, sample_store
from .config import build_stores, load_settings
from .models import StaleError, StoreError
from .retry import describe_error
from .sync import NOTE_OK, Change, Plan, SafetyStop, check_safety, make_plan, settle, was_written

log = logging.getLogger("stock_sync")

JST = ZoneInfo("Asia/Tokyo")
REQUEST_INTERVAL_SECONDS = 0.6  # 書き込みのたびに空ける間隔
CHANGE_FIELDS = ["日時", "SKU", "商品名", "店舗", "変更前", "変更後", "理由"]
ALERT_FIELDS = ["日時", "種類", "SKU", "商品名", "内容"]
RUN_LOG_FIELDS = ["実行日時", "取得元", "書き込み", "商品数", "変更", "持ち越し", "失敗", "メモ"]
NOTE_PENDING = "そろっていません"  # 画面(docs/logic.js)と同じ言葉にする


def load_dotenv(path: Path) -> None:
    """手元で動かすとき用。.env の内容を環境変数に読み込む(設定済みの値は上書きしない)。"""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def write_json(path: Path, data: dict) -> None:
    """途中で止まっても壊れたファイルが残らないよう、別の名前で書いてから置きかえる。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def csv_safe(value: str) -> str:
    """表計算ソフトで式として動く文字で始まる値は、先頭に ' を付ける。-200 のような数はそのまま出す。"""
    if value[:1] in ("=", "+", "-", "@", "\t", "\r", "\n") and value and not re.fullmatch(r"[+-]?\d+(\.\d+)?", value):
        return "'" + value
    return value


def reset_sample_data(data_dir: Path, source: str) -> None:
    """見本の記録と本物の記録を、同じ場所で混ぜない。"""
    mode = read_json(data_dir / "status.json").get("mode")
    if mode == "sample" and source == "real":
        log.info("%s にある見本の記録を消して、本物の記録を始めます", data_dir)
        for name, fields in (("changes.csv", CHANGE_FIELDS), ("alerts.csv", ALERT_FIELDS)):
            (data_dir / name).unlink(missing_ok=True)
            append_csv(data_dir / name, fields, [])
        (data_dir / "run_log.csv").unlink(missing_ok=True)
        (data_dir / "status.json").unlink()
    elif mode == "real" and source == "sample":
        raise ValueError(f"{data_dir} には本物の店舗の記録があります。見本は --data-dir と --state で別の場所を指定してください")


def append_csv(path: Path, fields: list[str], rows: list[dict]) -> None:
    is_new = not path.exists()
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8-sig" if is_new else "utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        if is_new:
            writer.writeheader()
        writer.writerows({key: csv_safe(str(value)) for key, value in row.items()} for row in rows)


def apply_changes(
    plan: Plan, stores: dict, sleep=time.sleep, record=lambda change, written: None
) -> tuple[list[Change], list[Change], list[tuple[Change, str]]]:
    """計画どおりに在庫を書きかえる。戻り値は (成功, 持ち越し, 失敗と理由)。

    1件ごとに record(change, written) を呼ぶ。written は True(書けた)・False(書いていない)・
    None(返事が届かず、書けたかどうか分からない)。
    """
    done: list[Change] = []
    carried: list[Change] = []
    failed: list[tuple[Change, str]] = []
    for index, change in enumerate(plan.changes):
        if index > 0:
            sleep(REQUEST_INTERVAL_SECONDS)
        written: bool | None
        try:
            stores[change.store_id].set_stock(change.item, change.after)
            done.append(change)
            written = True
        except StaleError:
            # 読んだあとに売れた、など。無理に上書きせず、次の回でそろえ直す
            carried.append(change)
            written = False
        except Exception as error:  # noqa: BLE001 - 1件の失敗で残りを止めない
            log.error("更新失敗: %s %s(%s)", change.store_id, change.sku, error)
            failed.append((change, str(error) if isinstance(error, RuntimeError) else describe_error(error)))
            written = False if isinstance(error, StoreError) else None
        record(change, written)
    return done, carried, failed


def recheck_failed(
    done: list[Change], failed: list[tuple[Change, str]], stores: dict, record
) -> tuple[list[Change], list[tuple[Change, str]]]:
    """失敗した分は、店の在庫をすぐに読み直して、本当は書けていなかったかを確かめる。"""
    done, still_failed = list(done), []
    latest: dict[str, dict] = {}
    for change, reason in failed:
        if change.store_id not in latest:
            try:
                latest[change.store_id] = stores[change.store_id].list_stock()
            except Exception as error:  # noqa: BLE001 - 読めなければ、次の回で見分ける
                log.warning("%s を読み直せませんでした(%s)", change.store_id, describe_error(error))
                latest[change.store_id] = {}
        item = latest[change.store_id].get(change.sku)
        if item is None:
            still_failed.append((change, reason))
            continue
        written = was_written(change.before, change.after, item.quantity)
        record(change, written)
        if written:
            done.append(change)
        else:
            still_failed.append((change, reason))
    return done, still_failed


def double_added_text(added: str) -> str:
    return f"2つ以上の店で在庫が増えました({added})。同じ入荷を両方に入れた場合は、1つの店で多い分を引いてください"


def run(args: argparse.Namespace) -> int:
    data_dir = Path(args.data_dir)
    state_path = Path(args.state)
    status_path = data_dir / "status.json"
    now = args.now or datetime.now(JST).strftime("%Y-%m-%d %H:%M")
    slack_url = os.environ.get("SLACK_WEBHOOK_URL", "")
    discord_url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    site_url = os.environ.get("SITE_URL", "")

    if args.source == "sample":
        reset_sample_data(data_dir, args.source)
        store_list = sample_store.create_stores(state_path.parent / "sample_stores")
        primary = sample_store.PRIMARY
        if not args.no_orders:
            sample_store.simulate_orders(store_list, now)
    else:
        settings = load_settings(args.config)
        store_list = build_stores(settings)
        primary = settings.primary
        reset_sample_data(data_dir, args.source)
    stores = {store.id: store for store in store_list}
    names = {store.id: store.name for store in store_list}

    state = read_json(state_path)
    if state.get("mode") != args.source:
        state = {}  # サンプルと本番の記録を混ぜない

    def finish(memo: str, stopped: str = "", code: int = 1) -> int:
        """途中で止めるときの後始末(画面への表示・ログ・通知)。在庫は何も書きかえない。"""
        status = read_json(status_path)
        status.update({"mode": args.source, "updated_at": now, "stopped": stopped or memo})
        data_dir.mkdir(parents=True, exist_ok=True)
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        append_csv(data_dir / "run_log.csv", RUN_LOG_FIELDS, [{
            "実行日時": now, "取得元": args.source, "書き込み": "なし", "商品数": "", "変更": "0",
            "持ち越し": "0", "失敗": "", "メモ": memo,
        }])
        message = notify.build_message(now, stopped=stopped or memo, site_url=site_url)
        if message and not args.quiet:
            notify.send(message, slack_url=slack_url, discord_url=discord_url)
        return code

    # 1店舗でも読めなかったら、何も書きかえない(読めなかった店舗を「在庫0」と誤解しないため)
    stocks = {}
    for store in store_list:
        try:
            stocks[store.id] = store.list_stock()
            log.info("%s: %s 商品の在庫を読みました", store.name, len(stocks[store.id]))
        except Exception as error:  # noqa: BLE001
            reason = str(error) if isinstance(error, RuntimeError) else describe_error(error)
            log.error("%s の在庫を読めませんでした(%s)", store.name, reason)
            return finish(f"{store.name} の在庫を読めなかったため、同期を見送りました({reason})")
        known_before = any(store.id in entry["stores"] for entry in state.get("skus", {}).values())
        if known_before and not stocks[store.id] and not args.allow_large:
            log.error("%s の商品が0件です", store.name)
            return finish(
                f"{store.name} の商品が、前回はあったのに1件も読めなかったため、同期を見送りました。"
                "本当に商品をなくした場合は、--allow-large を付けて(GitHubでは「多くの変更を許す」を選んで)実行してください"
            )

    plan = make_plan(stocks, state, primary)
    # 前の回が途中で止まり、まだ知らせていない売り越しがあれば、この回で知らせる
    plan.oversold.extend((sku, name, short) for sku, name, short in state.get("unreported_oversold", []))
    plan.double_added.extend((sku, name, added) for sku, name, added in state.get("unreported_double_added", []))
    safety_message = ""
    if not args.allow_large:
        try:
            check_safety(plan, state)
        except SafetyStop as stop:
            safety_message = str(stop)
            if args.apply:
                log.error("%s", safety_message)
                return finish(safety_message, stopped=safety_message)

    if args.apply:
        # サンプルの店舗は通信しないので、間隔を空けない
        wait = (lambda seconds: None) if args.source == "sample" else time.sleep
        # 書きこむ前に「これから書く」と記録し、1件ごとに結果で直す。途中で止まっても、
        # 次の回が、書けた分を「また売れた」と数えないようにするため
        results: dict[Change, bool | None] = {change: None for change in plan.changes}

        def progress() -> dict:
            return settle(
                plan,
                [change for change, written in results.items() if written is False],
                [change for change, written in results.items() if written is None],
            ) | {"mode": args.source}

        def save_progress() -> None:
            write_json(state_path, progress() | {
                "notified_unregistered": state.get("notified_unregistered", []),
                "unreported_oversold": [list(entry) for entry in plan.oversold],
                "unreported_double_added": [list(entry) for entry in plan.double_added],
            })

        def record(change: Change, written: bool | None) -> None:
            results[change] = written
            save_progress()

        if plan.changes:
            previous_text = state_path.read_text(encoding="utf-8") if state_path.exists() else None
            save_progress()
            if args.before_write:
                try:
                    subprocess.run(["bash", args.before_write], check=True, timeout=120)
                except (OSError, subprocess.SubprocessError) as error:
                    log.error("記録を保存できませんでした(%s)", type(error).__name__)
                    if previous_text is None:
                        state_path.unlink()
                    else:
                        state_path.write_text(previous_text, encoding="utf-8")
                    return finish("書きかえる前の記録を保存できなかったため、同期を見送りました")
        done, carried, failed = apply_changes(plan, stores, sleep=wait, record=record)
        if failed:
            done, failed = recheck_failed(done, failed, stores, record)
        not_applied = carried + [change for change, _ in failed]
        new_state = progress()
    else:
        done, carried, failed = [], [], []
        not_applied = list(plan.changes)
        new_state = state

    # まだそろっていない在庫は、画面には「今の実際の数」を出す
    statuses = {status.sku: status for status in plan.statuses}
    for change in not_applied:
        status = statuses[change.sku]
        status.quantities[change.store_id] = change.before
        if status.note == NOTE_OK:
            status.note = NOTE_PENDING

    # 同じ「未登録」を毎回通知しないよう、知らせた分を覚えておく
    known = set(map(tuple, state.get("notified_unregistered", [])))
    current = {(sku, store_id) for sku, _, store_id in plan.unregistered}
    fresh = [f"{name}({sku})→ {names[store_id]}" for sku, name, store_id in plan.unregistered if (sku, store_id) not in known]
    if args.apply:
        new_state["notified_unregistered"] = sorted(map(list, current))
        write_json(state_path, new_state)

    def describe(change: Change) -> dict:
        return {
            "sku": change.sku, "name": change.name, "store": names[change.store_id],
            "before": change.before, "after": change.after, "reason": change.reason,
        }

    # 「確認のみ」では記録が進まず、同じ売り越しが毎回見つかる。前の回に知らせた分は、もう知らせない
    last = read_json(status_path)
    told = [] if args.apply or last.get("applied") is not False else [
        (entry["sku"], entry["short"]) for entry in last.get("oversold", [])
    ]
    data_dir.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps(
            {
                "mode": args.source,
                "updated_at": now,
                "applied": bool(args.apply),
                "primary": primary,
                "stores": [{"id": store.id, "name": store.name} for store in store_list],
                "skus": [dataclasses.asdict(status) for status in plan.statuses],
                "last_changes": [describe(c) for c in done],
                "pending": [describe(c) for c in not_applied],
                "oversold": [{"sku": sku, "name": name, "short": short} for sku, name, short in plan.oversold],
                "unregistered": [{"sku": sku, "name": name, "store": names[s]} for sku, name, s in plan.unregistered],
                "failed": [dict(describe(c), error=reason) for c, reason in failed],
                "warning": safety_message,
                "stopped": "",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    if done:
        append_csv(data_dir / "changes.csv", CHANGE_FIELDS, [{
            "日時": now, "SKU": c.sku, "商品名": c.name, "店舗": names[c.store_id],
            "変更前": str(c.before), "変更後": str(c.after), "理由": c.reason,
        } for c in done])
    alerts = [
        {"日時": now, "種類": "売り越しの可能性", "SKU": sku, "商品名": name,
         "内容": f"在庫より {short}個多く売れました。注文の確認が必要です"}
        for sku, name, short in plan.oversold
    ] + [
        {"日時": now, "種類": "入荷の二重入力の可能性", "SKU": sku, "商品名": name, "内容": double_added_text(added)}
        for sku, name, added in plan.double_added
    ] + [
        {"日時": now, "種類": "同期の失敗", "SKU": c.sku, "商品名": c.name, "内容": f"{names[c.store_id]}: {reason}"}
        for c, reason in failed
    ]
    if alerts and args.apply:
        append_csv(data_dir / "alerts.csv", ALERT_FIELDS, alerts)
    append_csv(data_dir / "run_log.csv", RUN_LOG_FIELDS, [{
        "実行日時": now, "取得元": args.source, "書き込み": "あり" if args.apply else "確認のみ",
        "商品数": str(len(plan.statuses)), "変更": str(len(done) if args.apply else len(plan.changes)),
        "持ち越し": str(len(carried)), "失敗": str(len(failed)), "メモ": safety_message,
    }])

    log.info(
        "完了(%s): 商品 %s件 / 変更 %s件 / 持ち越し %s件 / 失敗 %s件",
        "書き込みあり" if args.apply else "確認のみ", len(plan.statuses),
        len(done) if args.apply else len(plan.changes), len(carried), len(failed),
    )
    for change in (done if args.apply else plan.changes):
        log.info("  %s %s: %s → %s(%s)", names[change.store_id], change.sku, change.before, change.after, change.reason)

    message = notify.build_message(
        now,
        oversold=[f"{name}({sku}): {short}個不足。注文の確認が必要です"
                  for sku, name, short in plan.oversold if (sku, short) not in told],
        double_added=[f"{name}({sku}): {double_added_text(added)}" for sku, name, added in plan.double_added] if args.apply else [],
        unregistered=fresh if args.apply else [],
        failed=[f"{names[c.store_id]} {c.name}({c.sku}): {reason}" for c, reason in failed],
        site_url=site_url,
    )
    notify_failed: list[str] = []
    if message and args.quiet:
        log.info("通知の内容(--quiet のため送信しません):\n%s", message)
    elif message:
        notify_failed = notify.send(message, slack_url=slack_url, discord_url=discord_url)
    return 1 if failed or notify_failed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="EC在庫の同期")
    parser.add_argument("--source", choices=["real", "sample"], default="real")
    parser.add_argument("--config", default="config/stores.toml")
    parser.add_argument("--data-dir", default="docs/data")
    parser.add_argument("--state", default="data/state.json", help="前回そろえたときの在庫数の記録")
    parser.add_argument("--apply", action="store_true", help="実際に在庫を書きかえる(付けなければ確認のみ)")
    parser.add_argument("--allow-large", action="store_true", help="一度に多くの商品が変わる場合も、止めずに実行する")
    parser.add_argument("--before-write", help="在庫を書きかえる直前に動かすスクリプト(記録の保存用)。失敗したら書きかえない")
    parser.add_argument("--now", help="記録する日時(YYYY-MM-DD HH:MM)。省略時は現在(日本時間)")
    parser.add_argument("--quiet", action="store_true", help="通知を送らず内容だけ表示する")
    parser.add_argument("--no-orders", action="store_true", help="サンプルで、注文の再現をしない")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    load_dotenv(Path(".env"))

    try:
        return run(args)
    except Exception as error:  # noqa: BLE001 - 想定外の失敗も通知してから終了する
        log.exception("処理が途中で止まりました")
        if not args.quiet:
            notify.send(
                f"【在庫の同期】処理が途中で止まりました\n{error if isinstance(error, ValueError) else describe_error(error)}",
                slack_url=os.environ.get("SLACK_WEBHOOK_URL", ""),
                discord_url=os.environ.get("DISCORD_WEBHOOK_URL", ""),
            )
        return 1


if __name__ == "__main__":
    sys.exit(main())
