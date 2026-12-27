"""Shopify の在庫を読み書きする(GraphQL Admin API)。

仕様(2026-10 版):
  ・認証: https://shopify.dev/docs/apps/build/authentication-authorization/client-credentials-grant
  ・在庫の読み取り: https://shopify.dev/docs/api/admin-graphql/latest/queries/productVariants
  ・在庫の書き込み: https://shopify.dev/docs/api/admin-graphql/latest/mutations/inventorySetQuantities

必要な権限(スコープ)は read_products・read_inventory・write_inventory。
"""

from __future__ import annotations

import time
import uuid
from typing import Callable

from . import http
from .models import StaleError, StockItem, StoreError, UnknownResultError
from .retry import call_with_retry

API_VERSION = "2026-10"
PAGE_SIZE = 50
THROTTLE_ATTEMPTS = 5

VARIANTS_QUERY = """
query Variants($first: Int!, $after: String, $locationId: ID!) {
  productVariants(first: $first, after: $after) {
    edges {
      node {
        sku
        title
        product { title }
        inventoryItem {
          id
          tracked
          inventoryLevel(locationId: $locationId) {
            quantities(names: ["available"]) { name quantity }
          }
        }
      }
    }
    pageInfo { hasNextPage endCursor }
  }
}
"""

LOCATIONS_QUERY = "query { locations(first: 10) { edges { node { id name } } } }"

SET_QUANTITY_MUTATION = """
mutation SetQuantity($input: InventorySetQuantitiesInput!, $idempotencyKey: String!) {
  inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
    inventoryAdjustmentGroup { reason }
    userErrors { code field message }
  }
}
"""


class ShopifyStore:
    def __init__(
        self,
        store_id: str,
        name: str,
        shop: str,
        client_id: str,
        client_secret: str,
        location_id: str = "",
        *,
        request: Callable[..., http.Response] = http.request,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.id = store_id
        self.name = name
        self.shop = shop
        self.location_id = location_id
        self._client_id = client_id
        self._client_secret = client_secret
        self._request = request
        self._sleep = sleep
        self._token = ""

    def _access_token(self) -> str:
        """アプリの Client ID と Client secret から、24時間有効なアクセストークンを受け取る。"""
        if self._token:
            return self._token
        response = call_with_retry(
            lambda: self._request(
                "POST",
                f"https://{self.shop}/admin/oauth/access_token",
                form={
                    "grant_type": "client_credentials",
                    "client_id": self._client_id,
                    "client_secret": self._client_secret,
                },
            ),
            sleep=self._sleep,
        )
        token = response.data.get("access_token")
        if not token:
            reason = response.data.get("error_description") or response.data.get("error") or f"HTTP {response.status}"
            raise StoreError(f"{self.name}: アクセストークンを取得できませんでした({reason})")
        self._token = token
        return token

    def _graphql(self, query: str, variables: dict | None = None) -> dict:
        url = f"https://{self.shop}/admin/api/{API_VERSION}/graphql.json"
        for attempt in range(THROTTLE_ATTEMPTS):
            response = call_with_retry(
                lambda: self._request(
                    "POST",
                    url,
                    headers={"X-Shopify-Access-Token": self._access_token()},
                    json_body={"query": query, "variables": variables or {}},
                ),
                sleep=self._sleep,
            )
            errors = response.data.get("errors")
            if not errors:
                if response.status != 200:
                    raise StoreError(f"{self.name}: APIがエラーを返しました(HTTP {response.status})")
                return response.data.get("data") or {}
            codes = {(e.get("extensions") or {}).get("code") for e in errors if isinstance(e, dict)}
            if "THROTTLED" in codes and attempt < THROTTLE_ATTEMPTS - 1:
                self._sleep(1.0 * (attempt + 1))  # 混雑時は少し待ってやり直す
                continue
            messages = " / ".join(str(e.get("message", e)) if isinstance(e, dict) else str(e) for e in errors) \
                if isinstance(errors, list) else str(errors)
            raise StoreError(f"{self.name}: APIがエラーを返しました({messages})")
        raise StoreError(f"{self.name}: 混雑のため処理できませんでした")

    def _location(self) -> str:
        if self.location_id:
            return self.location_id
        edges = (self._graphql(LOCATIONS_QUERY).get("locations") or {}).get("edges") or []
        if len(edges) != 1:
            names = "、".join(edge["node"]["name"] for edge in edges) or "なし"
            raise StoreError(
                f"{self.name}: 在庫の保管場所が1つに決まりません({names})。設定に location_id を書いてください"
            )
        self.location_id = edges[0]["node"]["id"]
        return self.location_id

    def list_stock(self) -> dict[str, StockItem]:
        location = self._location()
        stock: dict[str, StockItem] = {}
        cursor = None
        while True:
            data = self._graphql(VARIANTS_QUERY, {"first": PAGE_SIZE, "after": cursor, "locationId": location})
            variants = data.get("productVariants") or {}
            if not isinstance(variants.get("edges"), list) or not isinstance(variants.get("pageInfo"), dict):
                # 「成功」でも中身がない返事を、「商品が0件」と取りちがえない
                raise StoreError(f"{self.name}: 返事に商品の一覧が入っていません")
            for edge in variants["edges"]:
                node = edge["node"]
                item = node.get("inventoryItem") or {}
                level = item.get("inventoryLevel")
                sku = (node.get("sku") or "").strip()
                # SKUのない商品、在庫を管理していない商品、この保管場所にない商品は対象外
                if not sku or not item.get("tracked") or not level:
                    continue
                available = next((q["quantity"] for q in level.get("quantities") or [] if q.get("name") == "available"), None)
                if available is None:
                    continue
                if sku in stock:
                    raise StoreError(f"{self.name}: SKU「{sku}」が複数の商品に付いています")
                title = (node.get("product") or {}).get("title") or ""
                variant = node.get("title") or ""
                name = title if variant in ("", "Default Title") else f"{title} {variant}".strip()
                stock[sku] = StockItem(sku, name, int(available), {"inventory_item_id": item["id"]})
            page = variants["pageInfo"]
            if not page.get("hasNextPage"):
                return stock
            cursor = page.get("endCursor")

    def set_stock(self, item: StockItem, quantity: int) -> None:
        """在庫数を書きかえる。読み取ったあとに在庫が動いていたら、書きかえずに StaleError にする。"""
        data = self._graphql(
            SET_QUANTITY_MUTATION,
            {
                "input": {
                    "name": "available",
                    "reason": "correction",
                    "quantities": [
                        {
                            "inventoryItemId": item.ref["inventory_item_id"],
                            "locationId": self._location(),
                            "quantity": quantity,
                            "changeFromQuantity": item.quantity,
                        }
                    ],
                },
                "idempotencyKey": str(uuid.uuid4()),
            },
        )
        result = data.get("inventorySetQuantities")
        if not isinstance(result, dict):
            raise UnknownResultError(f"{self.name}: {item.sku} の書きかえの結果が、返事に入っていません")
        errors = result.get("userErrors") or []
        if not errors:
            return
        if any(e.get("code") == "CHANGE_FROM_QUANTITY_STALE" for e in errors):
            raise StaleError(f"{self.name}: {item.sku} の在庫が同時に動いたため、次の回に持ち越します")
        raise StoreError(f"{self.name}: {item.sku} を更新できませんでした({errors[0].get('message', '')})")
