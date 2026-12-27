"""新しくなったBASEのリフレッシュトークンを、店舗ごとに GitHub Secrets へ保存する(GitHubの上で使う)。

使い方:
    python -m stock_sync.save_tokens     # GH_TOKEN と GITHUB_REPOSITORY が必要
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

from .base import TokenStore
from .config import Settings, load_settings, refresh_token_env


def set_secret(name: str, value: str) -> None:
    # 値は引数ではなく標準入力で渡す(実行中のコマンドの一覧に出さないため)
    subprocess.run(
        ["gh", "secret", "set", name, "--repo", os.environ["GITHUB_REPOSITORY"]],
        input=value, text=True, check=True, timeout=60,
    )


def save_tokens(settings: Settings, tokens: TokenStore, save: Callable[[str, str], None] = set_secret) -> int:
    """保存した数を返す。1つ失敗しても、残りは保存する(古いトークンは使えなくなるため)。"""
    saved, failed = 0, []
    for spec in settings.stores:
        token = tokens.load(spec.id) if spec.type == "base" else ""
        if not token:
            continue
        try:
            save(refresh_token_env(spec), token)
            saved += 1
        except (OSError, subprocess.SubprocessError):
            failed.append(refresh_token_env(spec))
    if failed:
        raise SystemExit(f"GitHub Secrets に保存できませんでした: {'、'.join(failed)}")
    return saved


def main(config: str = "config/stores.toml", path: str = ".base_token.json") -> int:
    if Path(path).exists():
        print(f"{save_tokens(load_settings(config), TokenStore(path))}件のトークンを保存しました")
    return 0


if __name__ == "__main__":
    sys.exit(main())
