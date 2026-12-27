"""ShopifyとBASEの窓口が、公式の仕様どおりの形でAPIを呼んでいるかを確かめる。

本物のAPIには接続せず、決まった応答を返す偽の通信を使う。
"""

import json
import urllib.error

import pytest

from stock_sync.base import BaseStore, TokenStore
from stock_sync.http import Response
from stock_sync.models import StaleError, StockItem, StoreError, UnknownResultError
from stock_sync.shopify import API_VERSION, ShopifyStore

LOCATION = "gid://shopify/Location/1"


class FakeApi:
    """呼ばれた内容を記録し、順番に用意した応答を返す。"""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, **options):
        self.calls.append({"method": method, "url": url, **options})
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def ok(data, status=200):
    return Response(status, data)


TOKEN = ok({"access_token": "shpat_test", "scope": "read_inventory", "expires_in": 86399})


def variant(sku, quantity, tracked=True, title="Default Title", product="商品"):
    return {"node": {
        "sku": sku, "title": title, "product": {"title": product},
        "inventoryItem": {
            "id": f"gid://shopify/InventoryItem/{sku}", "tracked": tracked,
            "inventoryLevel": {"quantities": [{"name": "available", "quantity": quantity}]},
        },
    }}


def variants_page(edges, next_cursor=None):
    return ok({"data": {"productVariants": {
        "edges": edges, "pageInfo": {"hasNextPage": bool(next_cursor), "endCursor": next_cursor},
    }}})


def shopify(api, location=LOCATION):
    return ShopifyStore("shop", "テスト店", "example.myshopify.com", "CLIENT", "SECRET", location,
                        request=api, sleep=lambda _: None)


def test_shopify_token_request_uses_client_credentials():
    api = FakeApi(TOKEN, variants_page([]))
    shopify(api).list_stock()
    token_call, query_call = api.calls
    assert token_call["method"] == "POST"
    assert token_call["url"] == "https://example.myshopify.com/admin/oauth/access_token"
    assert token_call["form"] == {"grant_type": "client_credentials", "client_id": "CLIENT", "client_secret": "SECRET"}
    assert query_call["url"] == f"https://example.myshopify.com/admin/api/{API_VERSION}/graphql.json"
    assert query_call["headers"] == {"X-Shopify-Access-Token": "shpat_test"}


def test_shopify_lists_tracked_variants_across_pages():
    api = FakeApi(
        TOKEN,
        variants_page([variant("A-1", 5), variant("", 9), variant("B-1", 3, tracked=False)], next_cursor="CUR"),
        variants_page([variant("C-1", 0, title="赤 / M", product="Tシャツ")]),
    )
    stock = shopify(api).list_stock()
    assert {sku: (item.name, item.quantity) for sku, item in stock.items()} == {
        "A-1": ("商品", 5),  # SKUなし・在庫管理なしの商品は対象外
        "C-1": ("Tシャツ 赤 / M", 0),
    }
    assert stock["A-1"].ref == {"inventory_item_id": "gid://shopify/InventoryItem/A-1"}
    first, second = api.calls[1]["json_body"]["variables"], api.calls[2]["json_body"]["variables"]
    assert (first["after"], first["locationId"]) == (None, LOCATION)
    assert second["after"] == "CUR"
    assert 'quantities(names: ["available"])' in api.calls[1]["json_body"]["query"]


def test_shopify_duplicate_sku_is_an_error():
    api = FakeApi(TOKEN, variants_page([variant("A-1", 5), variant("A-1", 2)]))
    with pytest.raises(StoreError, match="複数の商品"):
        shopify(api).list_stock()


def test_shopify_finds_the_only_location_when_not_configured():
    locations = ok({"data": {"locations": {"edges": [{"node": {"id": LOCATION, "name": "倉庫"}}]}}})
    api = FakeApi(TOKEN, locations, variants_page([]))
    shopify(api, location="").list_stock()
    assert api.calls[2]["json_body"]["variables"]["locationId"] == LOCATION

    two = ok({"data": {"locations": {"edges": [
        {"node": {"id": "1", "name": "倉庫"}}, {"node": {"id": "2", "name": "店舗"}},
    ]}}})
    with pytest.raises(StoreError, match="location_id"):
        shopify(FakeApi(TOKEN, two), location="").list_stock()


def test_shopify_set_stock_sends_the_expected_quantity_and_an_idempotency_key():
    api = FakeApi(TOKEN, ok({"data": {"inventorySetQuantities": {"userErrors": []}}}))
    item = StockItem("A-1", "商品", 5, {"inventory_item_id": "gid://shopify/InventoryItem/A-1"})
    shopify(api).set_stock(item, 3)

    body = api.calls[1]["json_body"]
    assert "@idempotent(key: $idempotencyKey)" in body["query"]
    assert len(body["variables"]["idempotencyKey"]) == 36
    assert body["variables"]["input"] == {
        "name": "available",
        "reason": "correction",
        "quantities": [{
            "inventoryItemId": "gid://shopify/InventoryItem/A-1",
            "locationId": LOCATION,
            "quantity": 3,
            "changeFromQuantity": 5,  # 読んだときの在庫数。変わっていたら書きかえない
        }],
    }


def test_shopify_stale_quantity_becomes_stale_error():
    error = {"code": "CHANGE_FROM_QUANTITY_STALE", "field": ["input"], "message": "stale"}
    api = FakeApi(TOKEN, ok({"data": {"inventorySetQuantities": {"userErrors": [error]}}}))
    with pytest.raises(StaleError):
        shopify(api).set_stock(StockItem("A-1", "商品", 5, {"inventory_item_id": "x"}), 3)


def test_shopify_other_user_errors_are_reported():
    error = {"code": "INVALID_QUANTITY", "field": ["input"], "message": "数量が不正です"}
    api = FakeApi(TOKEN, ok({"data": {"inventorySetQuantities": {"userErrors": [error]}}}))
    with pytest.raises(StoreError, match="数量が不正です") as info:
        shopify(api).set_stock(StockItem("A-1", "商品", 5, {"inventory_item_id": "x"}), 3)
    assert not isinstance(info.value, StaleError)


def test_shopify_waits_and_retries_when_throttled():
    throttled = ok({"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]})
    waits = []
    store = ShopifyStore("shop", "テスト店", "example.myshopify.com", "C", "S", LOCATION,
                         request=FakeApi(TOKEN, throttled, throttled, variants_page([variant("A-1", 1)])),
                         sleep=waits.append)
    assert list(store.list_stock()) == ["A-1"]
    assert waits == [1.0, 2.0]


def test_shopify_retries_on_server_errors_and_reports_other_api_errors():
    server_error = urllib.error.HTTPError("https://x", 502, "bad gateway", None, None)
    api = FakeApi(TOKEN, server_error, variants_page([]))
    assert shopify(api).list_stock() == {}

    denied = ok({"errors": [{"message": "Access denied for productVariants field."}]})
    with pytest.raises(StoreError, match="Access denied"):
        shopify(FakeApi(TOKEN, denied)).list_stock()


def test_shopify_token_failure_is_explained():
    api = FakeApi(ok({"error": "shop_not_permitted"}, status=400))
    with pytest.raises(StoreError, match="shop_not_permitted"):
        shopify(api).list_stock()


BASE_TOKEN = ok({"access_token": "ACCESS", "token_type": "bearer", "expires_in": 3600, "refresh_token": "NEW_REFRESH"})


def base(api, token_store=None, refresh="OLD_REFRESH"):
    return BaseStore("base", "BASE店", "CLIENT", "SECRET", refresh, "https://example.com/callback",
                     token_store=token_store, request=api, sleep=lambda _: None)


def base_item(item_id, identifier, stock, variations=()):
    return {"item_id": item_id, "title": f"商品{item_id}", "identifier": identifier, "stock": stock,
            "variations": list(variations)}


def test_base_refreshes_the_token_and_saves_the_new_refresh_token(tmp_path):
    token_store = TokenStore(tmp_path / "token.json")
    api = FakeApi(BASE_TOKEN, ok({"items": []}))
    base(api, token_store).list_stock()

    token_call, list_call = api.calls
    assert token_call["method"] == "POST"
    assert token_call["url"] == "https://api.thebase.in/1/oauth/token"
    assert token_call["form"] == {
        "grant_type": "refresh_token", "client_id": "CLIENT", "client_secret": "SECRET",
        "refresh_token": "OLD_REFRESH", "redirect_uri": "https://example.com/callback",
    }
    assert list_call["headers"] == {"Authorization": "Bearer ACCESS"}
    assert token_store.load("base") == "NEW_REFRESH"
    assert json.loads((tmp_path / "token.json").read_text()) == {"base": "NEW_REFRESH"}

    # 次の回は、保存された新しいトークンを使う(古いトークンは使わない)
    api2 = FakeApi(BASE_TOKEN, ok({"items": []}))
    base(api2, token_store).list_stock()
    assert api2.calls[0]["form"]["refresh_token"] == "NEW_REFRESH"


def test_base_lists_items_and_variations_across_pages():
    full_page = [base_item(n, f"SKU-{n}", n) for n in range(100)]
    last_page = [
        base_item(200, "", 0, variations=[
            {"variation_id": 11, "variation": "赤", "variation_stock": 4, "variation_identifier": "TS-RED"},
            {"variation_id": 12, "variation": "青", "variation_stock": 0, "variation_identifier": ""},
        ]),
        base_item(201, "", 7),  # 商品コードのない商品は対象外
    ]
    api = FakeApi(BASE_TOKEN, ok({"items": full_page}), ok({"items": last_page}))
    stock = base(api).list_stock()

    assert len(stock) == 101
    assert stock["SKU-5"] == StockItem("SKU-5", "商品5", 5)
    assert stock["SKU-5"].ref == {"item_id": 5}
    assert (stock["TS-RED"].name, stock["TS-RED"].quantity) == ("商品200 赤", 4)
    assert stock["TS-RED"].ref == {"item_id": 200, "variation_id": 11}
    assert [call["url"] for call in api.calls[1:]] == [
        "https://api.thebase.in/1/items?limit=100&offset=0",
        "https://api.thebase.in/1/items?limit=100&offset=100",
    ]


def test_base_set_stock_for_simple_item_and_variation():
    api = FakeApi(BASE_TOKEN, ok({"item": {}}), ok({"item": {}}))
    store = base(api)
    store.set_stock(StockItem("SKU-1", "商品", 5, {"item_id": 1}), 3)
    store.set_stock(StockItem("TS-RED", "商品 赤", 4, {"item_id": 200, "variation_id": 11}), 2)

    simple, variation = api.calls[1], api.calls[2]
    assert simple["url"] == "https://api.thebase.in/1/items/edit_stock"
    assert simple["form"] == {"item_id": "1", "stock": "3"}
    assert variation["form"] == {"item_id": "200", "variation_id": "11", "variation_stock": "2"}


def test_base_error_responses_are_reported_with_their_description():
    limit = ok({"error": "hour_api_limit", "error_description": "1時間のAPIの利用上限を超えました。"}, status=400)
    with pytest.raises(StoreError, match="利用上限"):
        base(FakeApi(BASE_TOKEN, limit)).list_stock()

    invalid = ok({"error": "invalid_grant", "error_description": "リフレッシュトークンが無効です。"}, status=400)
    with pytest.raises(StoreError, match="リフレッシュトークンが無効"):
        base(FakeApi(invalid)).list_stock()

    with pytest.raises(StoreError, match="設定されていません"):
        base(FakeApi(), refresh="").list_stock()


def test_base_duplicate_item_code_is_an_error():
    api = FakeApi(BASE_TOKEN, ok({"items": [base_item(1, "SAME", 1), base_item(2, "SAME", 2)]}))
    with pytest.raises(StoreError, match="複数の商品"):
        base(api).list_stock()


@pytest.mark.parametrize("empty", [{}, {"data": []}])
def test_success_without_contents_is_not_read_as_zero_products(empty):
    with pytest.raises(StoreError, match="商品の一覧"):
        base(FakeApi(BASE_TOKEN, ok(empty))).list_stock()
    with pytest.raises(StoreError, match="商品の一覧"):
        shopify(FakeApi(TOKEN, ok(empty))).list_stock()


def test_empty_page_in_the_middle_is_an_error():
    full_page = [base_item(n, f"SKU-{n}", n) for n in range(100)]
    with pytest.raises(StoreError, match="商品の一覧"):
        base(FakeApi(BASE_TOKEN, ok({"items": full_page}), ok({}))).list_stock()


def test_write_reply_without_a_result_is_unknown():
    with pytest.raises(UnknownResultError):
        base(FakeApi(BASE_TOKEN, ok({}))).set_stock(StockItem("SKU-1", "商品", 5, {"item_id": 1}), 3)
    with pytest.raises(UnknownResultError):
        shopify(FakeApi(TOKEN, ok({}))).set_stock(StockItem("A-1", "商品", 5, {"inventory_item_id": "x"}), 3)
