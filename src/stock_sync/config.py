"""店舗の設定ファイル(TOML)を読み込み、店舗ごとの窓口を作る。"""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .base import BaseStore, TokenStore
from .shopify import ShopifyStore

TYPES = ("shopify", "base")
_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class ConfigError(ValueError):
    """設定ファイルの書き方に誤りがあるときのエラー。"""


@dataclass(frozen=True)
class StoreSpec:
    id: str
    name: str
    type: str
    options: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Settings:
    primary: str  # 最初にそろえるときの基準にする店舗
    stores: tuple[StoreSpec, ...]


def load_settings(path: str | Path) -> Settings:
    with open(path, "rb") as f:
        return parse_settings(tomllib.load(f))


def parse_settings(data: dict) -> Settings:
    entries = data.get("stores") or []
    if len(entries) < 2:
        raise ConfigError("店舗を2つ以上書いてください([[stores]] を追加します)")

    specs = []
    seen = set()
    for number, entry in enumerate(entries, start=1):
        where = f"{number}件目の店舗"
        store_id = str(entry.get("id", "")).strip()
        name = str(entry.get("name", "")).strip()
        store_type = str(entry.get("type", "")).strip()
        if not _ID_PATTERN.match(store_id):
            raise ConfigError(f"{where}: id は半角の英小文字・数字・ハイフンで書いてください")
        if store_id in seen:
            raise ConfigError(f"{where}: id「{store_id}」が重複しています")
        if not name:
            raise ConfigError(f"{where}: name(画面に出す店舗名)を書いてください")
        if store_type not in TYPES:
            raise ConfigError(f"{where}: type は {' / '.join(TYPES)} のどちらかです")
        options = {k: v for k, v in entry.items() if k not in ("id", "name", "type")}
        if store_type == "shopify" and not re.fullmatch(r"[a-z0-9][a-z0-9-]*\.myshopify\.com", str(options.get("shop", ""))):
            raise ConfigError(f"{where}: shop は「店舗名.myshopify.com」の形で書いてください")
        if store_type == "base" and not str(options.get("redirect_uri", "")).startswith("https://"):
            raise ConfigError(f"{where}: redirect_uri(BASEのアプリに登録したコールバックURL)を書いてください")
        seen.add(store_id)
        specs.append(StoreSpec(store_id, name, store_type, options))

    token_names = [refresh_token_env(spec) for spec in specs if spec.type == "base"]
    if len(set(token_names)) < len(token_names):
        raise ConfigError("BASEの店舗が複数あるときは、店舗ごとに別の refresh_token_env を書いてください")

    primary = str(data.get("primary", "")).strip()
    if primary not in seen:
        raise ConfigError("primary(基準にする店舗の id)を、店舗の一覧にあるものから選んでください")
    return Settings(primary, tuple(specs))


def refresh_token_env(spec: StoreSpec) -> str:
    """BASEのリフレッシュトークンを入れる環境変数(GitHub Secrets)の名前。"""
    return str(spec.options.get("refresh_token_env") or "BASE_REFRESH_TOKEN")


def _secret(spec: StoreSpec, key: str, default_name: str) -> str:
    """秘密の値は設定ファイルに書かず、環境変数から読む。設定ファイルには環境変数の名前だけを書く。"""
    env_name = str(spec.options.get(key) or default_name)
    value = os.environ.get(env_name, "")
    if not value:
        raise ConfigError(f"{spec.name}: 環境変数 {env_name} が設定されていません(.env または GitHub Secrets)")
    return value


def build_stores(settings: Settings, token_path: str | Path = ".base_token.json") -> list:
    stores = []
    for spec in settings.stores:
        if spec.type == "shopify":
            stores.append(
                ShopifyStore(
                    spec.id,
                    spec.name,
                    spec.options["shop"],
                    _secret(spec, "client_id_env", "SHOPIFY_CLIENT_ID"),
                    _secret(spec, "client_secret_env", "SHOPIFY_CLIENT_SECRET"),
                    str(spec.options.get("location_id", "")),
                )
            )
        else:
            token_store = TokenStore(token_path)
            env_name = refresh_token_env(spec)
            refresh_token = os.environ.get(env_name, "")
            if not refresh_token and not token_store.load(spec.id):
                raise ConfigError(f"{spec.name}: 環境変数 {env_name} が設定されていません(.env または GitHub Secrets)")
            stores.append(
                BaseStore(
                    spec.id,
                    spec.name,
                    _secret(spec, "client_id_env", "BASE_CLIENT_ID"),
                    _secret(spec, "client_secret_env", "BASE_CLIENT_SECRET"),
                    refresh_token,
                    spec.options["redirect_uri"],
                    token_store=token_store,
                )
            )
    return stores
