"""BASE の在庫を読み書きする(BASE API v1)。

仕様:
  ・認証: https://docs.thebase.in/api/oauth/refresh_token
  ・商品一覧: https://docs.thebase.in/api/items/
  ・在庫の更新: https://docs.thebase.in/api/items/edit_stock

BASE API を使うには、BASE Developers での申請と承諾が必要(read_items・write_items の権限)。
アクセストークンは1時間で切れるため、毎回リフレッシュトークンから取り直す。
リフレッシュトークンは取り直すたびに新しくなるので、保存し直す必要がある(token_store)。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Callable

from . import http
from .models import StockItem, StoreError, UnknownResultError
from .retry import call_with_retry

API_ROOT = "https://api.thebase.in/1"
PAGE_SIZE = 100


class TokenStore:
    """新しくなったリフレッシュトークンをファイルに保存する(秘密情報なので、Gitには含めない)。"""

    def __init__(self, path: str | Path = ".base_token.json"):
        self.path = Path(path)

    def load(self, store_id: str) -> str:
        if not self.path.exists():
            return ""
        return json.loads(self.path.read_text(encoding="utf-8")).get(store_id, "")

    def save(self, store_id: str, refresh_token: str) -> None:
        data = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        data[store_id] = refresh_token
        self.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        self.path.chmod(0o600)


class BaseStore:
    def __init__(
        self,
        store_id: str,
        name: str,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        redirect_uri: str,
        *,
        token_store: TokenStore | None = None,
        request: Callable[..., http.Response] = http.request,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.id = store_id
        self.name = name
        self._client_id = client_id
        self._client_secret = client_secret
        self._redirect_uri = redirect_uri
        self._token_store = token_store
        # 保存済みのトークンがあれば、そちらが新しい
        self._refresh_token = (token_store.load(store_id) if token_store else "") or refresh_token
        self._request = request
        self._sleep = sleep
        self._token = ""

    def _call(self, method: str, path: str, **options) -> http.Response:
        response = call_with_retry(lambda: self._request(method, API_ROOT + path, **options), sleep=self._sleep)
        if response.status != 200 or "error" in response.data:
            reason = response.data.get("error_description") or response.data.get("error") or f"HTTP {response.status}"
            raise StoreError(f"{self.name}: {reason}")
        return response

    def _access_token(self) -> str:
        if self._token:
            return self._token
        if not self._refresh_token:
            raise StoreError(f"{self.name}: リフレッシュトークンが設定されていません")
        data = self._call(
            "POST",
            "/oauth/token",
            form={
                "grant_type": "refresh_token",
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "refresh_token": self._refresh_token,
                "redirect_uri": self._redirect_uri,
            },
        ).data
        self._token = data.get("access_token", "")
        if not self._token:
            raise StoreError(f"{self.name}: アクセストークンを取得できませんでした")
        if data.get("refresh_token"):
            self._refresh_token = data["refresh_token"]
            if self._token_store:
                self._token_store.save(self.id, self._refresh_token)
        return self._token

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._access_token()}"}

    def list_stock(self) -> dict[str, StockItem]:
        stock: dict[str, StockItem] = {}
        offset = 0
        while True:
            items = self._call(
                "GET", f"/items?limit={PAGE_SIZE}&offset={offset}", headers=self._headers()
            ).data.get("items")
            if not isinstance(items, list):
                # 「成功」でも中身がない返事を、「商品が0件」と取りちがえない
                raise StoreError(f"{self.name}: 返事に商品の一覧が入っていません")
            for item in items:
                for sku, entry in self._entries(item):
                    if sku in stock:
                        raise StoreError(f"{self.name}: 商品コード「{sku}」が複数の商品に付いています")
                    stock[sku] = entry
            if len(items) < PAGE_SIZE:
                return stock
            offset += PAGE_SIZE

    @staticmethod
    def _entries(item: dict):
        """1つの商品から、(商品コード, 在庫)を取り出す。種類(色・サイズなど)がある商品は、種類ごとに1件。"""
        variations = item.get("variations") or []
        if variations:
            for variation in variations:
                sku = (variation.get("variation_identifier") or "").strip()
                if sku:
                    yield sku, StockItem(
                        sku,
                        f"{item.get('title', '')} {variation.get('variation', '')}".strip(),
                        int(variation.get("variation_stock") or 0),
                        {"item_id": item["item_id"], "variation_id": variation["variation_id"]},
                    )
            return
        sku = (item.get("identifier") or "").strip()
        if sku:
            yield sku, StockItem(sku, item.get("title", ""), int(item.get("stock") or 0), {"item_id": item["item_id"]})

    def set_stock(self, item: StockItem, quantity: int) -> None:
        form = {"item_id": str(item.ref["item_id"])}
        if "variation_id" in item.ref:
            form["variation_id"] = str(item.ref["variation_id"])
            form["variation_stock"] = str(quantity)
        else:
            form["stock"] = str(quantity)
        response = self._call("POST", "/items/edit_stock", headers=self._headers(), form=form)
        if "item" not in response.data:
            raise UnknownResultError(f"{self.name}: {item.sku} の書きかえの結果が、返事に入っていません")
