from uuid import uuid4

import pytest

from conftest import B2B, B2C, SERVICE, actor
from neomarket.api import fail
from neomarket.b2c import B2BUnavailable, LocalB2B
from neomarket.main import DEFAULT_CATEGORY, retry_pending
from test_b2b import decision, quantities, stock_request


def test_add_sku_increments_quantity_if_already_in_cart(market):
    _, sku = market.listing()
    market.add_cart(sku, 2)
    cart = market.add_cart(sku, 3)
    assert len(cart["items"]) == 1 and cart["items"][0]["quantity"] == 5


def test_get_cart_enriched_with_b2b_data(market):
    product, sku = market.listing()
    market.add_cart(sku, 2)
    [item] = market.call("GET", B2C + "/cart", market.buyer)["items"]
    assert item["product_id"] == product["id"] and item["name"] == sku["name"]
    assert item["available_quantity"] == 5 and item["line_total"] == 1800
    assert item["image"]["url"] == sku["images"][0]["url"]


@pytest.mark.parametrize("hard", [False, True])
def test_blocking_removes_items_from_buyer_and_guest_carts(market, hard):
    product, sku = market.listing()
    _, other_sku = market.listing()
    guest = {"X-Session-Id": str(uuid4())}
    market.add_cart(sku)
    market.add_cart(other_sku)
    market.add_cart(sku, headers=guest)
    decision(market, product, hard=hard)
    [item] = market.call("GET", B2C + "/cart", market.buyer)["items"]
    assert item["sku_id"] == other_sku["id"]
    assert market.call("GET", B2C + "/cart", guest)["items"] == []


def test_product_under_review_stays_in_cart_with_distinct_reason(market):
    product, sku = market.listing()
    market.add_cart(sku)
    market.call("PATCH", B2B + f"/products/{product['id']}", market.seller, json={"title": "Changed"})
    [item] = market.call("GET", B2C + "/cart", market.buyer)["items"]
    assert not item["is_available"] and item["unavailable_reason"] == "ON_MODERATION"
    validation = market.call("POST", B2C + "/cart/validate", market.buyer)
    assert not validation["is_valid"]
    assert validation["issues"][0]["type"] == "PRODUCT_BLOCKED"


def test_cart_quantity_validation_empty_response_and_add_errors(market):
    path = B2C + "/cart"
    buyer = market.buyer
    expected = {"items": [], "items_count": 0, "subtotal": 0, "is_valid": True}
    assert market.call("GET", path, buyer) == expected
    product, sku = market.listing()
    market.add_cart(sku, 2)
    market.call("PATCH", path + f"/items/{sku['id']}", buyer, 422, json={"quantity": 0})
    assert market.call("GET", path, buyer)["items_count"] == 2
    market.call("POST", path + "/items", buyer, 409, json={"sku_id": sku["id"], "quantity": 4})
    error = market.call("POST", path + "/items", buyer, 400, json={"sku_id": sku["id"]})
    assert error["code"] == "INVALID_REQUEST" and error["message"]
    market.call("POST", path + "/items", buyer, 400, json={"sku_id": "invalid", "quantity": 1})
    market.call("POST", path + "/items", buyer, 404, json={"sku_id": str(uuid4()), "quantity": 1})
    decision(market, product)
    market.call("POST", path + "/items", buyer, 404, json={"sku_id": sku["id"], "quantity": 1})
    market.call("DELETE", path, buyer, 204)
    assert market.call("GET", path, buyer) == expected


def test_partial_stock_is_visible_but_cart_still_needs_validation(market):
    _, sku = market.listing()
    market.add_cart(sku, 3)
    market.stock(sku, 1)
    cart = market.call("GET", B2C + "/cart", market.buyer)
    [item] = cart["items"]
    assert item["is_available"] and item["available_quantity"] == 1
    assert item["unavailable_reason"] == "QUANTITY_REDUCED" and not cart["is_valid"]
    validation = market.call("POST", B2C + "/cart/validate", market.buyer)
    assert validation["issues"][0]["type"] == "QUANTITY_REDUCED"


def test_guest_cart_merged_on_login(market):
    _, sku = market.listing()
    guest = {"X-Session-Id": str(uuid4())}
    market.add_cart(sku, 2, guest)
    market.add_cart(sku, 1)
    merged = market.call("POST", B2C + "/cart/merge", market.buyer | guest)
    assert merged["items_count"] == 2
    assert market.call("GET", B2C + "/cart", guest)["items"] == []
    assert market.call("POST", B2C + "/cart/merge", market.buyer | guest)["items_count"] == 2


def test_catalog_returns_filtered_sorted_products(market):
    product = market.product(characteristics=[{"name": "color", "value": "red"}])
    sku = market.sku(product, price=250, discount=50)
    market.approve(market.claim())
    expensive, _ = market.listing(characteristics=[{"name": "color", "value": "red"}])
    market.listing(characteristics=[{"name": "color", "value": "blue"}])
    market.listing(stock=0, characteristics=[{"name": "color", "value": "red"}])
    market.add_cart(sku)
    params = {"category_id": DEFAULT_CATEGORY, "sort": "price_asc", "filters[color]": "red", "limit": 1}
    first = market.call("GET", B2C + "/products", market.buyer, params=params)
    second = market.call("GET", B2C + "/products", params=dict(params, offset=1))
    assert first["total_count"] == second["total_count"] == 2
    assert first["offset"] == 0 and second["offset"] == 1
    assert first["items"] == [{
        "id": product["id"], "title": product["title"], "image": product["images"][0]["url"],
        "price": 200, "in_stock": True, "is_in_cart": True,
    }]
    assert [item["id"] for item in second["items"]] == [expensive["id"]]
    data = market.call("GET", B2C + "/catalog/products",
                       params={"sort": "price_asc", "filter[attributes][color]": "red"})
    assert [item["id"] for item in data["items"]] == [product["id"], expensive["id"]]


def test_facets_return_counts_per_filter_value(market):
    for brand, color, stock in (("A", "red", 5), ("A", "blue", 5), ("A", "red", 5),
                                ("A", "green", 0), ("B", "red", 5)):
        market.listing(stock=stock, characteristics=[{"name": "color", "value": color},
                                                     {"name": "brand", "value": brand}])
    result = market.call("GET", B2C + "/catalog/facets",
                         params={"category_id": DEFAULT_CATEGORY, "filters[brand]": "A", "limit": 1})
    assert result["category_id"] == DEFAULT_CATEGORY
    facet = next(item for item in result["facets"] if item["name"] == "color")
    assert {item["value"]: item["count"] for item in facet["values"]} == {"red": 2, "blue": 1}
    for filters in ({"brand": "A"}, {"filters": '{"brand":["A"]}'}):
        data = market.call("GET", B2C + "/catalog/facets", params={"category_id": DEFAULT_CATEGORY} | filters)
        assert data == result


def test_catalog_empty_and_unknown_categories_and_invalid_facet_filters(market):
    empty = market.call("GET", B2C + "/products", params={"category_id": DEFAULT_CATEGORY})
    assert empty == {"items": [], "total_count": 0, "offset": 0, "limit": 20}
    for path in ("/products", "/catalog/facets"):
        market.call("GET", B2C + path, status=404, params={"category_id": str(uuid4())})
    market.call("GET", B2C + "/catalog/facets", status=400)
    market.call("GET", B2C + "/catalog/facets", status=400,
                params={"category_id": DEFAULT_CATEGORY, "filters": '["brand"]'})


def test_catalog_discount_sort_keeps_products_without_an_image(market):
    plain, _ = market.listing()
    discounted = market.product(images=[])
    market.sku(discounted, price=500, discount=100)
    market.approve(market.claim())
    listing = market.call("GET", B2C + "/products", params={"sort": "discount_desc"})
    assert [item["id"] for item in listing["items"]] == [discounted["id"], plain["id"]]
    assert listing["items"][0]["price"] == 400
    assert listing["items"][0]["image"].startswith("data:image/gif;base64,")


def test_invalid_sort_returns_400(market):
    error = market.call("GET", B2C + "/products?sort=unknown", status=400)
    assert error["code"] == "INVALID_REQUEST"
    assert all(value in error["message"] for value in
               ("rating", "popularity", "price_asc", "price_desc", "date_desc", "discount_desc"))


def unavailable(*args, **kwargs):
    raise B2BUnavailable()


def b2c_app(market):
    return next(route.app for route in market.app.routes if route.path == "/b2c")


def test_b2b_unavailable_returns_502(market, monkeypatch):
    monkeypatch.setattr(b2c_app(market).state.b2b, "catalog", unavailable)
    market.call("GET", B2C + "/products", status=502)
    market.call("GET", B2C + "/catalog/facets", status=502, params={"category_id": DEFAULT_CATEGORY})


def test_product_card_returns_full_data_with_skus(market):
    product, sku = market.listing(description="Listing details")
    view = market.call("GET", B2C + f"/catalog/products/{product['id']}")
    assert view["description"] == "Listing details"
    assert view["skus"][0]["id"] == sku["id"]


def test_cost_price_absent_in_response(market):
    product, _ = market.listing()
    response = market.client.get(B2C + f"/catalog/products/{product['id']}")
    assert response.status_code == 200 and "cost_price" not in response.text


def test_blocked_product_returns_404(market):
    product, _ = market.listing()
    decision(market, product)
    market.call("GET", B2C + f"/catalog/products/{product['id']}", status=404)


def test_sku_without_stock_is_shown_as_unavailable(market):
    product, _ = market.listing()
    unavailable_sku = market.sku(product, stock=0)
    market.approve(market.claim())
    view = market.call("GET", B2C + f"/catalog/products/{product['id']}")
    variant = next(sku for sku in view["skus"] if sku["id"] == unavailable_sku["id"])
    assert not variant["is_available"] and variant["available_quantity"] == 0


def test_last_available_unit_can_disappear_from_catalog_without_hiding_details(market):
    product, sku = market.listing(stock=1)
    market.call("POST", B2B + "/inventory/reserve", SERVICE, json=stock_request((sku, 1)))
    assert market.call("GET", B2C + "/catalog/products")["items"] == []
    detail = market.call("GET", B2C + f"/catalog/products/{product['id']}")
    assert not detail["has_stock"]
    assert detail["skus"][0]["available_quantity"] == 0


def test_buyer_card_normalizes_image_ordering_without_changing_b2b(market):
    image = {"url": "https://example.com/image.png", "ordering": -5}
    product = market.product(images=[image])
    market.sku(product, images=[image, {"url": ""}])
    market.approve(market.claim())
    view = market.call("GET", B2C + f"/catalog/products/{product['id']}")
    assert [img["ordering"] for img in view["images"]] == [0]
    assert [img["ordering"] for img in view["skus"][0]["images"]] == [0]
    assert market.get_product(product)["images"][0]["ordering"] == -5


def test_buyer_card_resolves_relative_images_and_omits_malformed_uris(market):
    product = market.product(images=[
        {"url": "/uploads/product%20photo.png"},
        {"url": "/uploads/product%ZZ.png"},
    ])
    market.sku(product, images=[
        {"url": "uploads/sku.png?v=%2f", "ordering": -1},
        {"url": "https://example.com/sku.png?v=%2"},
    ])
    market.approve(market.claim())
    view = market.call("GET", B2C + f"/catalog/products/{product['id']}")
    assert [image["url"] for image in view["images"]] == ["http://testserver/uploads/product%20photo.png"]
    assert [image["url"] for image in view["skus"][0]["images"]] == ["http://testserver/uploads/sku.png?v=%2f"]
    seller_view = market.get_product(product)
    assert seller_view["images"][1]["url"] == "/uploads/product%ZZ.png"
    assert seller_view["skus"][0]["images"][1]["url"] == "https://example.com/sku.png?v=%2"


def order_setup(market):
    _, sku = market.listing()
    market.add_cart(sku, 2)
    return sku, market.checkout_details()


def test_checkout_creates_paid_order_with_fixed_prices(market):
    sku, details = order_setup(market)
    order = market.checkout(details)
    assert order["status"] == "PAID" and order["total"] == 1800
    assert "region" not in order["address"] and "card_last4" not in order["payment_method"]
    with market.app.state.database.transaction() as db:
        db.save("skus", sku["id"], dict(db.get("skus", sku["id"]), price=1000))
    view = market.call("GET", B2C + f"/orders/{order['id']}", market.buyer)
    assert view["items"][0]["unit_price"] == 900
    assert market.call("GET", B2C + "/cart", market.buyer)["items"] == []
    assert quantities(market, sku) == (3, 2)


def test_checkout_changed_snapshot_and_long_comment_leave_cart_intact(market):
    sku, details = order_setup(market)
    snapshot = [{"sku_id": sku["id"], "quantity": 1, "unit_price": 900}]
    validation = market.checkout(dict(details, items_snapshot=snapshot), status=422)
    assert not validation["is_valid"]
    assert validation["cart"]["items_count"] == 2 and validation["issues"][0]["sku_id"] == sku["id"]
    error = market.checkout(dict(details, comment="A" * 1001), status=400)
    assert error["code"] == "INVALID_REQUEST" and error["message"]
    assert quantities(market, sku) == (5, 0)
    assert market.records("orders") == [] and market.records("reservations") == []
    assert market.checkout(dict(details, comment="A" * 1000))["comment"] == "A" * 1000


def test_checkout_same_snapshot_with_insufficient_stock_returns_failed_skus(market):
    _, first = market.listing()
    _, second = market.listing()
    for sku in (first, second):
        market.add_cart(sku, 2)
    market.stock(second, 1)
    snapshot = [{"sku_id": sku["id"], "quantity": 2, "unit_price": 900} for sku in (first, second)]
    error = market.checkout(dict(market.checkout_details(), items_snapshot=snapshot), status=409)
    assert error["code"] == "RESERVE_FAILED"
    assert error["details"]["failed_items"] == [{
        "sku_id": second["id"], "requested": 2, "available": 1, "reason": "INSUFFICIENT_STOCK",
    }]
    assert quantities(market, first) == (5, 0) and quantities(market, second) == (1, 0)
    assert market.records("orders") == [] and market.records("reservations") == []


def test_checkout_empty_cart_with_nonempty_snapshot_returns_cart_validation(market):
    sku, details = order_setup(market)
    market.call("DELETE", B2C + "/cart", market.buyer, 204)
    assert market.checkout(details, status=400)["code"] == "EMPTY_CART"
    snapshot = [{"sku_id": sku["id"], "quantity": 2, "unit_price": 900}]
    validation = market.checkout(dict(details, items_snapshot=snapshot), status=422)
    assert not validation["is_valid"] and not validation["cart"]["items"]
    assert validation["issues"][0]["sku_id"] == sku["id"]


def test_checkout_reports_changed_price_even_when_stock_is_zero(market):
    sku, details = order_setup(market)
    market.stock(sku, 0)
    with market.app.state.database.transaction() as db:
        db.save("skus", sku["id"], dict(db.get("skus", sku["id"]), price=1000))
    snapshot = [{"sku_id": sku["id"], "quantity": 2, "unit_price": 900}]
    validation = market.checkout(dict(details, items_snapshot=snapshot), status=422)
    assert {issue["type"] for issue in validation["issues"]} == {"PRICE_CHANGED", "OUT_OF_STOCK"}
    assert validation["cart"]["subtotal"] == validation["cart"]["items"][0]["line_total"] == 2000


def test_checkout_with_deleted_product_reports_snapshot_price_mismatch_first(market):
    product, sku = market.listing()
    market.add_cart(sku)
    market.call("DELETE", B2B + f"/products/{product['id']}", market.seller, 204)
    details = market.checkout_details()
    stale = {"sku_id": sku["id"].upper(), "quantity": 1, "unit_price": 800}
    validation = market.checkout(dict(details, items_snapshot=[stale]), status=422)
    assert {issue["type"] for issue in validation["issues"]} == {"PRODUCT_DELETED", "PRICE_CHANGED"}
    assert {issue["sku_id"] for issue in validation["issues"]} == {sku["id"]}
    assert validation["cart"]["subtotal"] == validation["cart"]["items"][0]["line_total"] == 900
    invalid = dict(stale, sku_id="invalid")
    error = market.checkout(dict(details, items_snapshot=[invalid]), status=400)
    assert error["code"] == "INVALID_REQUEST"
    assert market.records("orders") == [] and market.records("reservations") == []


@pytest.mark.parametrize("target, reason", [("products", "PRODUCT_DELETED"), ("skus", "SKU_NOT_FOUND")])
def test_checkout_reports_reservation_failure_for_deleted_product_or_sku(market, target, reason):
    product, sku = market.listing()
    market.add_cart(sku)
    key = product["id"] if target == "products" else sku["id"]
    market.call("DELETE", B2B + f"/{target}/{key}", market.seller, 204)
    snapshot = [{"sku_id": sku["id"], "quantity": 1, "unit_price": 900}]
    result = market.checkout(dict(market.checkout_details(), items_snapshot=snapshot), status=409)
    assert result["code"] == "RESERVE_FAILED"
    assert result["details"]["failed_items"][0]["reason"] == reason


def test_cart_and_checkout_use_replenished_stock_after_out_of_stock_event(market):
    _, sku = market.listing(stock=2)
    market.add_cart(sku, 2)
    market.call("POST", B2B + "/inventory/reserve", SERVICE, json=stock_request((sku, 2)))
    assert market.call("GET", B2C + "/cart", market.buyer)["items"][0]["available_quantity"] == 0
    market.stock(sku, 7)
    assert market.add_cart(sku)["items"][0]["available_quantity"] == 5
    market.call("PATCH", B2C + f"/cart/items/{sku['id']}", market.buyer, json={"quantity": 4})
    assert market.checkout(market.checkout_details())["items"][0]["quantity"] == 4


def test_partial_reserve_failure_returns_409(market, monkeypatch):
    sku, details = order_setup(market)

    def reserve_fails(db, order_id, key, items):
        LocalB2B.reserve(db, order_id, key, items)
        fail(409, "INSUFFICIENT_STOCK", "Simulated second SKU failure")

    monkeypatch.setattr(b2c_app(market).state.b2b, "reserve", reserve_fails)
    error = market.checkout(details, status=409)
    assert error["code"] == "RESERVE_FAILED"
    assert quantities(market, sku) == (5, 0)
    assert market.records("orders") == [] and market.records("reservations") == []


def test_idempotency_returns_existing_order(market):
    sku, details = order_setup(market)
    first = market.checkout(details)
    assert market.checkout(details) == first
    assert quantities(market, sku) == (3, 2)


def test_checkout_rejects_changed_payload_for_same_key(market):
    sku, details = order_setup(market)
    market.checkout(details)
    error = market.checkout(details | {"comment": "Changed"}, status=409)
    assert error["code"] == "IDEMPOTENCY_CONFLICT"
    assert quantities(market, sku) == (3, 2)


def test_b2b_unavailable_returns_503(market, monkeypatch):
    sku, details = order_setup(market)
    monkeypatch.setattr(b2c_app(market).state.b2b, "reserve", unavailable)
    market.checkout(details, status=503)
    assert quantities(market, sku) == (5, 0)
    assert market.call("GET", B2C + "/cart", market.buyer)["items_count"] == 2


def order_to_cancel(market):
    sku, details = order_setup(market)
    order = market.checkout(details)
    return sku, order, B2C + f"/orders/{order['id']}/cancel"


def test_cancel_paid_order_transitions_to_cancelled(market):
    sku, _, path = order_to_cancel(market)
    result = market.call("POST", path, market.buyer, json={"reason": "Changed mind"})
    assert result["status"] == "CANCELLED" and result["cancel_reason"] == "Changed mind"
    assert "region" not in result["address"]
    assert "card_last4" not in result["payment_method"] and "card_brand" not in result["payment_method"]
    market.call("POST", path, market.buyer, 409)
    assert quantities(market, sku) == (5, 0)


def test_cancel_serializes_legacy_address_within_schema_limits(market):
    _, order, path = order_to_cancel(market)
    long_city = "A" * 201
    with market.app.state.database.transaction() as db:
        stored = db.get("orders", order["id"])
        stored["address"].update(city=long_city, recipient_phone="invalid")
        db.save("orders", order["id"], stored)
    address = market.call("POST", path, market.buyer)["address"]
    assert address["city"] == long_city[:200] and "recipient_phone" not in address
    assert market.records("orders")[0]["address"]["city"] == long_city


def test_unreserve_failure_transitions_to_cancel_pending(market, monkeypatch):
    sku, order, path = order_to_cancel(market)
    gateway = b2c_app(market).state.b2b
    with monkeypatch.context() as patch:
        patch.setattr(gateway, "unreserve", unavailable)
        assert market.call("POST", path, market.buyer)["status"] == "CANCEL_PENDING"
        assert quantities(market, sku) == (3, 2)
    retry_pending(market.app.state.database, gateway)
    assert market.call("GET", B2C + f"/orders/{order['id']}", market.buyer)["status"] == "CANCELLED"
    assert quantities(market, sku) == (5, 0)


@pytest.mark.parametrize("status", ["ASSEMBLING", "DELIVERING"])
def test_cancel_in_progress_releases_stock(market, status):
    sku, order, path = order_to_cancel(market)
    with market.app.state.database.transaction() as db:
        db.save("orders", order["id"], dict(order, status=status))
    assert market.call("POST", path, market.buyer)["status"] == "CANCELLED"
    assert quantities(market, sku) == (5, 0)


def test_cancel_delivered_order_returns_409(market):
    sku, order, path = order_to_cancel(market)
    with market.app.state.database.transaction() as db:
        db.save("orders", order["id"], dict(order, status="DELIVERED"))
    error = market.call("POST", path, market.buyer, 409)
    assert (error["code"], error["details"]["current_status"]) == ("CANCEL_NOT_ALLOWED", "DELIVERED")
    assert quantities(market, sku) == (3, 2)


def test_other_user_order_returns_404(market):
    _, order, path = order_to_cancel(market)
    other = actor("buyer")[1]
    market.call("GET", B2C + f"/orders/{order['id']}", other, 404)
    market.call("POST", path, other, 404)
