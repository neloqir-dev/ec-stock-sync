"""架空の3店舗で2日分(30分ごと)の同期を再現し、sample/ と docs/data/(公開画面)に置く。

途中で「2つの店舗で同時に最後の在庫が売れた(売り越し)」という出来事も1回起こす。

使い方:
    PYTHONPATH=src python scripts/make_sample_data.py
"""

from __future__ import annotations

import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

from stock_sync import main as app
from stock_sync import sample_store

ROOT = Path(__file__).resolve().parent.parent
START = datetime(2026, 11, 26, 9, 0)
ROUNDS = 96  # 30分ごと × 2日
OVERSELL_ROUND = 61


def main() -> None:
    work = Path(tempfile.mkdtemp())
    data_dir, state = work / "data", work / "state" / "state.json"
    stores = sample_store.create_stores(state.parent / "sample_stores")

    # 最初は、店舗ごとに在庫数が少しずれている状態から始める
    stores[1].sell("CF-DRIP-50", 3)
    stores[2].sell("GD-FILTER-100", 5)

    scripted = frozenset({"GF-SET-A"})  # この商品だけは、下の筋書きどおりに動かす
    for number in range(ROUNDS):
        now = (START + timedelta(minutes=30 * number)).strftime("%Y-%m-%d %H:%M")
        sample_store.simulate_orders(stores, now, skip=scripted)
        if number == 30:
            stores[2].sell("GF-SET-A", 3)  # Shopifyの2号店で3個売れて、残り2個になる
        if number == OVERSELL_ROUND:
            # 残り2個のギフトセットが、2つの店舗でほぼ同時に合計3個売れた(売り越し)
            stores[0].sell("GF-SET-A", 2)
            stores[1].sell("GF-SET-A", 1)
        args = [
            "--source", "sample", "--data-dir", str(data_dir), "--state", str(state),
            "--now", now, "--apply", "--quiet", "--no-orders",
        ]
        if number == 0:
            args.append("--allow-large")
        app.main(args)

    (data_dir / "run_log.csv").unlink()
    for target in (ROOT / "sample", ROOT / "docs" / "data"):
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(data_dir, target)
    shutil.rmtree(work)
    print("サンプルデータを作成しました")


if __name__ == "__main__":
    main()
