import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal
from urllib.parse import urljoin, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from . import b2b
from .api import attributes, fail, page, principal, require_service_key, service
from .b2b import DB, InventoryItem
from .storage import identifier, timestamp

router = APIRouter(prefix="/api/v1")
ADDRESS_LIMITS = {
    "country": 100, "region": 200, "city": 200, "street": 200, "building": 50,
    "apartment": 50, "postal_code": 20, "recipient_name": 200, "comment": 500,
}
PHONE_PATTERN = r"^\+?[0-9]{10,15}$"
CARD_LAST4_PATTERN = r"^[0-9]{4}$"
CATALOG_SORTS = {
    "rating": "rating", "popularity": "popular", "price_asc": "price_asc",
    "price_desc": "price_desc", "date_desc": "created_desc", "discount_desc": "discount_desc",
}
EMPTY_PRODUCT_IMAGE = "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7"


class B2BUnavailable(Exception):
    pass


class LocalB2B:
    def __init__(self, service_key):
        self.service_key = service_key

    def catalog(self, db, *, headers, category_id=None, **options):
        require_service_key(headers.get("X-Service-Key", ""), self.service_key)
        if category_id and not db.get("categories", category_id):
            fail(404, "NOT_FOUND", "Category not found")
        return b2b.service_catalog(db, category_id=category_id, **options)

    reserve = staticmethod(b2b.reserve_stock)
    unreserve = staticmethod(b2b.release_stock)


class Quantity(BaseModel):
    quantity: int = Field(ge=1)


class CartItemAdd(Quantity):
    sku_id: UUID


class Address(BaseModel):
    country: str = Field(min_length=1, max_length=ADDRESS_LIMITS["country"])
    region: str | None = Field(default=None, max_length=ADDRESS_LIMITS["region"])
    city: str = Field(min_length=1, max_length=ADDRESS_LIMITS["city"])
    street: str = Field(min_length=1, max_length=ADDRESS_LIMITS["street"])
    building: str = Field(min_length=1, max_length=ADDRESS_LIMITS["building"])
    apartment: str | None = Field(default=None, max_length=ADDRESS_LIMITS["apartment"])
    postal_code: str | None = Field(default=None, max_length=ADDRESS_LIMITS["postal_code"])
    recipient_name: str | None = Field(default=None, max_length=ADDRESS_LIMITS["recipient_name"])
    recipient_phone: str | None = Field(default=None, pattern=PHONE_PATTERN)
    is_default: bool = False
    comment: str | None = Field(default=None, max_length=ADDRESS_LIMITS["comment"])


class Payment(BaseModel):
    type: Literal["CARD", "SBP", "WALLET"]
    card_last4: str | None = Field(default=None, pattern=CARD_LAST4_PATTERN)
    card_brand: Literal["VISA", "MASTERCARD", "MIR"] | None = None
    is_default: bool = False


class OrderItemSnapshot(Quantity):
    sku_id: UUID
    unit_price: int = Field(ge=0)


class Checkout(BaseModel):
    address_id: str
    payment_method_id: str
    comment: str | None = Field(default=None, max_length=1000)
    items_snapshot: list[OrderItemSnapshot] | None = None


class Cancellation(BaseModel):
    reason: str | None = Field(default=None, max_length=500)


class EventProductRef(BaseModel):
    product_id: str


class EventSkuStock(EventProductRef):
    sku_id: str
    available_quantity: int = Field(ge=0)


class B2BEvent(BaseModel):
    event_type: Literal["PRODUCT_BLOCKED", "PRODUCT_HARD_BLOCKED", "SKU_OUT_OF_STOCK", "SKU_BACK_IN_STOCK"]
    idempotency_key: str = Field(min_length=1)
    occurred_at: datetime
    payload: dict


def receive_b2b_event(db, event):
    key = event["idempotency_key"]
    if db.get("b2c_inbox", key):
        return
    db.save("b2c_inbox", key, event)
    payload = event["payload"]
    if event["event_type"] in {"SKU_OUT_OF_STOCK", "SKU_BACK_IN_STOCK"}:
        previous = db.get("b2c_stock_events", payload["sku_id"])
        instant = datetime.fromisoformat(event["occurred_at"])
        if not previous or instant >= datetime.fromisoformat(previous["occurred_at"]):
            db.save("b2c_stock_events", payload["sku_id"], event)
        return

    sku_ids = {sku["id"] for sku in db.all("skus") if sku["product_id"] == payload["product_id"]}
    for cart_key, cart in db.items("carts"):
        remaining = {
            sku_id: item for sku_id, item in cart["items"].items()
            if sku_id not in sku_ids and item.get("product_id") != payload["product_id"]
        }
        if len(remaining) != len(cart["items"]):
            cart["items"] = remaining
            save_cart(db, cart_key, cart)


@router.post("/b2b/events", status_code=202, dependencies=[Depends(service)])
def b2b_event(body: B2BEvent, db: DB):
    schema = EventSkuStock if body.event_type.startswith("SKU_") else EventProductRef
    try:
        payload = schema.model_validate(body.payload).model_dump()
    except ValueError:
        fail(422, "INVALID_PAYLOAD", "Invalid B2B event payload")
    if body.occurred_at.tzinfo is None:
        fail(422, "INVALID_PAYLOAD", "Event timestamp must contain a time zone")
    if db.get("b2c_inbox", body.idempotency_key):
        fail(409, "DUPLICATE_EVENT", "B2B event already received")
    receive_b2b_event(db, dict(body.model_dump(mode="json"), payload=payload))
    return Response(status_code=202)


def session_id(request):
    try:
        return str(UUID(request.headers.get("X-Session-Id", "")))
    except ValueError:
        fail(400, "SESSION_REQUIRED", "Guest carts require a valid X-Session-Id")


def cart_key(request):
    if request.headers.get("Authorization"):
        return "buyer:" + principal(request, "buyer")
    return "guest:" + session_id(request)


def item_view(db, entry, base_url):
    sku = db.get("skus", entry["sku_id"])
    if not sku:
        return dict(entry, available_quantity=0, is_available=False,
                    unavailable_reason="PRODUCT_DELETED")
    product = db.get("products", sku["product_id"])
    quantity = sku["active_quantity"]
    reason = None
    if not product or product["deleted"]:
        reason = "PRODUCT_DELETED"
    elif product["status"] == "ON_MODERATION":
        reason = "ON_MODERATION"
    elif product["status"] != "MODERATED":
        reason = "PRODUCT_BLOCKED"
    elif quantity < entry["quantity"]:
        reason = "OUT_OF_STOCK" if not quantity else "QUANTITY_REDUCED"
    price = b2b.final_price(sku)
    item = dict(entry, product_id=sku["product_id"], product_title=product["title"] if product else None,
                name=sku["name"], sku_code=sku["article"],
                unit_price=price, line_total=price * entry["quantity"],
                available_quantity=quantity if b2b.published(product) else 0,
                is_available=reason in {None, "QUANTITY_REDUCED"}, unavailable_reason=reason)
    images = buyer_images(sku["images"], base_url)
    if images:
        item["image"] = images[0]
    return item


def load_cart(db, key):
    return db.get("carts", key) or {"id": None, "items": {}, "updated_at": None}


def save_cart(db, key, cart):
    cart.update(id=cart["id"] or identifier(), updated_at=timestamp())
    db.save("carts", key, cart)


def cart_view(db, cart, base_url):
    items = [item_view(db, item, base_url) for item in cart["items"].values()]
    metadata = {key: cart[key] for key in ("id", "updated_at") if cart.get(key) is not None}
    return dict(metadata, items=items, items_count=sum(item["quantity"] for item in items),
                subtotal=sum(item["line_total"] for item in items),
                is_valid=all(item["unavailable_reason"] is None for item in items))


def validate_cart(db, cart, base_url, snapshot=None):
    view = cart_view(db, cart, base_url)
    issues = []
    expected = {str(item.sku_id): item.unit_price for item in snapshot} if snapshot is not None else {}
    for item in view["items"]:
        reason = item["unavailable_reason"]
        if reason is not None:
            issues.append({"sku_id": item["sku_id"], "type": "PRODUCT_BLOCKED" if reason == "ON_MODERATION" else reason,
                           "message": "Product is being reviewed" if reason == "ON_MODERATION"
                           else "SKU is unavailable for the requested quantity",
                           "old_value": item["quantity"], "new_value": item["available_quantity"]})
        old_price = expected.get(item["sku_id"], item["unit_price_at_add"])
        compare_price = item["sku_id"] in expected or reason in {None, "OUT_OF_STOCK", "QUANTITY_REDUCED"}
        if compare_price and old_price != item["unit_price"]:
            issues.append({"sku_id": item["sku_id"], "type": "PRICE_CHANGED", "message": "Price changed",
                           "old_value": old_price, "new_value": item["unit_price"]})
    return {"is_valid": not issues, "cart": view, "issues": issues}


def ensure_session_stock(db, sku_id, quantity, *, unavailable_status=409):
    sku = db.get("skus", sku_id)
    product = sku and db.get("products", sku["product_id"])
    if not product or product["deleted"]:
        fail(404, "NOT_FOUND", "SKU not found")
    if not b2b.published(product):
        fail(unavailable_status, "SKU_UNAVAILABLE", "Product is unavailable")
    if sku["active_quantity"] < quantity:
        fail(409, "SKU_UNAVAILABLE", "SKU is unavailable for the requested quantity")
    return sku


@router.get("/cart")
def get_cart(request: Request, db: DB):
    return cart_view(db, load_cart(db, cart_key(request)), str(request.base_url))


@router.delete("/cart", status_code=204)
def clear_cart(request: Request, db: DB):
    db.remove("carts", cart_key(request))


@router.post("/cart/items")
def add_item(body: CartItemAdd, request: Request, db: DB):
    key = cart_key(request)
    cart = load_cart(db, key)
    sku_id = str(body.sku_id)
    current = cart["items"].get(sku_id)
    quantity = body.quantity + (current["quantity"] if current else 0)
    sku = ensure_session_stock(db, sku_id, quantity, unavailable_status=404)
    price = b2b.final_price(sku)
    cart["items"][sku_id] = dict(
        (current or {}), sku_id=sku_id, quantity=quantity, unit_price_at_add=price,
        product_id=sku["product_id"], name=sku["name"], sku_code=sku["article"],
        unit_price=price, line_total=quantity * price,
    )
    save_cart(db, key, cart)
    return cart_view(db, cart, str(request.base_url))


@router.patch("/cart/items/{sku_id}")
def update_item(sku_id: str, body: Quantity, request: Request, db: DB):
    key = cart_key(request)
    cart = load_cart(db, key)
    if sku_id not in cart["items"]:
        fail(404, "NOT_FOUND", "Cart item not found")
    sku = ensure_session_stock(db, sku_id, body.quantity)
    price = b2b.final_price(sku)
    cart["items"][sku_id].update(quantity=body.quantity, unit_price_at_add=price,
                                 unit_price=price, line_total=price * body.quantity)
    save_cart(db, key, cart)
    return cart_view(db, cart, str(request.base_url))


@router.delete("/cart/items/{sku_id}")
def remove_item(sku_id: str, request: Request, db: DB):
    key = cart_key(request)
    cart = load_cart(db, key)
    cart["items"].pop(sku_id, None)
    save_cart(db, key, cart)
    return cart_view(db, cart, str(request.base_url))


@router.post("/cart/validate")
def validate(request: Request, db: DB):
    return validate_cart(db, load_cart(db, cart_key(request)), str(request.base_url))


@router.post("/cart/merge")
def merge(request: Request, db: DB):
    key = "buyer:" + principal(request, "buyer")
    guest_key = "guest:" + session_id(request)
    cart, guest = load_cart(db, key), load_cart(db, guest_key)
    if guest["items"]:
        for sku_id, item in guest["items"].items():
            existing = cart["items"].get(sku_id)
            if existing:
                existing["quantity"] = max(existing["quantity"], item["quantity"])
            else:
                cart["items"][sku_id] = item
        save_cart(db, key, cart)
        db.remove("carts", guest_key)
    return cart_view(db, cart, str(request.base_url))


def buyer_images(images, base_url):
    valid = []
    for image in images:
        url = image["url"]
        if not url or re.search(r'[\s<>"{}|\\^`]', url):
            continue
        try:
            url = urljoin(base_url, url)
            parts = urlsplit(url)
        except ValueError:
            continue
        if parts.scheme and (parts.netloc or parts.path) and not re.search(r"%(?![0-9A-Fa-f]{2})", url):
            valid.append(dict(image, url=url))
    offset = max(0, -min((image["ordering"] for image in valid), default=0))
    return [dict(image, ordering=image["ordering"] + offset) for image in valid]


def buyer_sku(sku, base_url):
    return {
        "id": sku["id"], "name": sku["name"], "sku_code": sku["article"],
        "price": b2b.final_price(sku), "old_price": sku["price"] if sku["discount"] else None,
        "available_quantity": sku["active_quantity"], "is_available": sku["active_quantity"] > 0,
        "in_stock": sku["active_quantity"] > 0,
        "attributes": attributes(sku["characteristics"]), "images": buyer_images(sku["images"], base_url),
    }


def product_card(db, product, base_url):
    skus = [buyer_sku(sku, base_url) for sku in product["skus"]]
    available = [sku for sku in skus if sku["is_available"]]
    cheapest = min(available or skus, key=lambda sku: sku["price"])
    category = db.get("categories", product["category_id"])
    return dict(
        id=product["id"], name=product["title"], slug=product["slug"], category=category,
        min_price=cheapest["price"], old_price=cheapest["old_price"], has_stock=bool(available),
        images=buyer_images(product["images"], base_url), seller={"id": product["seller_id"]},
        rating=None, reviews_count=0,
    )


def catalog_filters(request, *, facet_query=False):
    params = request.query_params
    filters = {}
    if "filters" in params:
        try:
            filters = json.loads(params["filters"])
        except ValueError:
            fail(400, "INVALID_FILTERS", "Expected a JSON filter object")
        if not isinstance(filters, dict) or any(
            not isinstance(value, (str, int, float, bool))
            for entry in filters.values()
            for value in (entry if isinstance(entry, list) else [entry])
        ):
            fail(400, "INVALID_FILTERS", "Expected scalar filter values")
    reserved = {"category_id", "seller_id", "price_min", "price_max", "filters", "q", "search", "sort", "limit", "offset"}
    for key in params:
        for prefix in ("filters[", "filter[attributes]["):
            if key.startswith(prefix) and key.endswith("]"):
                filters[key[len(prefix):-1]] = params.getlist(key)
                break
        else:
            if facet_query and key not in reserved and "[" not in key:
                filters[key] = params.getlist(key)
    try:
        prices = {
            name: int(value) if (value := params.get(name, params.get(f"filter[{name}]"))) is not None else None
            for name in ("price_min", "price_max")
        }
    except ValueError:
        fail(400, "INVALID_FILTERS", "Prices must be integers")
    if any(value is not None and value < 0 for value in prices.values()):
        fail(400, "INVALID_FILTERS", "Prices must be non-negative")
    if prices["price_min"] is not None and prices["price_max"] is not None and prices["price_min"] > prices["price_max"]:
        fail(400, "INVALID_FILTERS", "Minimum price must not exceed maximum price")
    identifiers = {}
    for name in ("category_id", "seller_id"):
        value = params.get(name, params.get(f"filter[{name}]"))
        try:
            identifiers[name] = str(UUID(value)) if value is not None else None
        except ValueError:
            fail(400, "INVALID_FILTERS", f"{name} must be a UUID")
    return dict(**identifiers,
                min_price=prices["price_min"], max_price=prices["price_max"],
                filters=b2b.filter_values(filters))


def catalog_query(request, db, search, sort, *, legacy=False, facet_query=False):
    sorts = dict(CATALOG_SORTS, new="created_desc") if legacy else CATALOG_SORTS
    if sort not in sorts:
        fail(400, "INVALID_SORT" if legacy else "INVALID_REQUEST",
             f"Invalid sort parameter. Allowed: {', '.join(sorts)}")
    try:
        return request.app.state.b2b.catalog(
            db, headers={"X-Service-Key": request.app.state.service_key}, search=search,
            sort=sorts[sort], **catalog_filters(request, facet_query=facet_query),
        )
    except B2BUnavailable:
        fail(502, "B2B_UNAVAILABLE", "Product catalog is temporarily unavailable")


@router.get("/catalog/products")
def catalog(request: Request, db: DB, q: Annotated[str | None, Query(max_length=200)] = None,
            sort: str = "popularity", limit: Annotated[int, Query(ge=1, le=100)] = 20,
            offset: Annotated[int, Query(ge=0)] = 0):
    base_url = str(request.base_url)
    return page([product_card(db, p, base_url) for p in catalog_query(request, db, q, sort, legacy=True)],
                limit, offset)


@router.get("/products")
def list_products(request: Request, db: DB, search: Annotated[str | None, Query(min_length=3, max_length=255)] = None,
                  sort: str = "rating", limit: Annotated[int, Query(ge=1, le=100)] = 20,
                  offset: Annotated[int, Query(ge=0)] = 0):
    products = catalog_query(request, db, search, sort)
    result = page(products, limit, offset)
    cart_product_ids = set()
    if request.headers.get("Authorization") or request.headers.get("X-Session-Id"):
        cart_product_ids = {item.get("product_id") for item in load_cart(db, cart_key(request))["items"].values()}
    items = []
    base_url = str(request.base_url)
    for product in result["items"]:
        images = buyer_images(product["images"], base_url)
        cover = min(images, key=lambda image: image["ordering"], default={"url": EMPTY_PRODUCT_IMAGE})
        items.append(dict(id=product["id"], title=product["title"], image=cover["url"], price=product["min_price"],
                          in_stock=True, is_in_cart=product["id"] in cart_product_ids))
    return dict(result, items=items)


@router.get("/catalog/facets")
def facets(request: Request, db: DB, category_id: UUID, q: str | None = None):
    counts = {}
    for product in catalog_query(request, db, q, "date_desc", facet_query=True):
        for name, value in attributes(product["characteristics"]).items():
            by_value = counts.setdefault(name, {})
            by_value[value] = by_value.get(value, 0) + 1
    return {"category_id": str(category_id),
            "facets": [{"name": key, "values": [{"value": value, "count": count}
                         for value, count in sorted(values.items())]}
                        for key, values in sorted(counts.items())]}


@router.get("/catalog/products/{product_id}")
def product_detail(product_id: str, request: Request, db: DB):
    data = b2b.public_product(product_id, db)
    base_url = str(request.base_url)
    return dict(product_card(db, data, base_url), description=data["description"],
                attributes=attributes(data["characteristics"]),
                skus=[buyer_sku(sku, base_url) for sku in data["skus"]])


def owned(db, collection, key, buyer):
    data = db.get(collection, key)
    if not data or data["buyer_id"] != buyer:
        fail(404, "NOT_FOUND", "Record not found")
    return data


def buyer_record(db, collection, buyer, body):
    key = identifier()
    value = db.save(collection, key, dict(body.model_dump(), id=key, buyer_id=buyer, created_at=timestamp()))
    return without_buyer(value)


def without_buyer(value):
    return {key: data for key, data in value.items() if key != "buyer_id"}


@router.post("/buyers/me/addresses", status_code=201)
def add_address(body: Address, request: Request, db: DB):
    return buyer_record(db, "addresses", principal(request, "buyer"), body)


@router.post("/buyers/me/payment-methods", status_code=201)
def add_payment(body: Payment, request: Request, db: DB):
    return buyer_record(db, "payments", principal(request, "buyer"), body)


def set_status(order, status, reason=None):
    order["status"] = status
    order["status_history"].append({"status": status, "changed_at": timestamp(), "reason": reason})


def order_view(order):
    address = {key: value for key, value in order["address"].items() if value is not None}
    payment = {key: value for key, value in order["payment_method"].items() if value is not None}
    # Older orders can contain snapshots recorded before these limits were enforced.
    for key in address.keys() & ADDRESS_LIMITS.keys():
        address[key] = address[key][:ADDRESS_LIMITS[key]]
    if "recipient_phone" in address and not re.fullmatch(PHONE_PATTERN, address["recipient_phone"]):
        del address["recipient_phone"]
    if "card_last4" in payment and not re.fullmatch(CARD_LAST4_PATTERN, payment["card_last4"]):
        del payment["card_last4"]
    return dict(order, address=address, payment_method=payment)


def snapshot_issues(cart, items):
    snapshot = {str(sku_id): quantity for sku_id, quantity in b2b.item_quantities(items).items()}
    expected = {key: item["quantity"] for key, item in cart["items"].items()}
    changed = [
        {"sku_id": sku_id, "type": "QUANTITY_REDUCED", "message": "Cart quantity changed",
         "old_value": snapshot.get(sku_id, 0), "new_value": expected.get(sku_id, 0)}
        for sku_id in dict.fromkeys([*snapshot, *expected])
        if snapshot.get(sku_id) != expected.get(sku_id)
    ]
    if len(snapshot) != len(items) and not changed:
        seen = set()
        for item in items:
            if item.sku_id in seen:
                changed.append({"sku_id": str(item.sku_id), "type": "QUANTITY_REDUCED",
                                "message": "SKU occurs more than once in the cart snapshot"})
                break
            seen.add(item.sku_id)
    return changed


def reservation_failures(db, items):
    failures = []
    for item in items:
        reason = item["unavailable_reason"]
        if reason == "QUANTITY_REDUCED":
            reason = "INSUFFICIENT_STOCK"
        elif reason == "PRODUCT_DELETED":
            product_id = item.get("product_id")
            product = db.get("products", product_id) if product_id else None
            if product and not product["deleted"]:
                reason = "SKU_NOT_FOUND"
        if reason in {"OUT_OF_STOCK", "INSUFFICIENT_STOCK", "PRODUCT_DELETED", "SKU_NOT_FOUND", "PRODUCT_BLOCKED"}:
            failures.append({
                "sku_id": item["sku_id"], "requested": item["quantity"],
                "available": item["available_quantity"], "reason": reason,
            })
    return failures


@router.post("/orders", status_code=201)
def checkout(body: Checkout, request: Request, db: DB):
    buyer = principal(request, "buyer")
    try:
        key = str(UUID(request.headers.get("Idempotency-Key", "")))
    except ValueError:
        fail(400, "IDEMPOTENCY_REQUIRED", "Provide a UUID as Idempotency-Key")
    scoped_key = f"{buyer}:{key}"
    existing = db.get("checkout_keys", scoped_key)
    instant = datetime.now(timezone.utc)
    payload = body.model_dump(mode="json")
    if existing and existing["expires_at"] > instant.isoformat():
        if existing["payload"] != payload:
            fail(409, "IDEMPOTENCY_CONFLICT", "Idempotency key was used with a different request")
        return order_view(owned(db, "orders", existing["id"], buyer))
    address = owned(db, "addresses", body.address_id, buyer)
    payment = owned(db, "payments", body.payment_method_id, buyer)
    cart = load_cart(db, "buyer:" + buyer)
    if not cart["items"] and not body.items_snapshot:
        fail(400, "EMPTY_CART", "Cart is empty")
    validation = validate_cart(db, cart, str(request.base_url), body.items_snapshot)
    if body.items_snapshot is not None:
        changed = snapshot_issues(cart, body.items_snapshot)
        if changed:
            return JSONResponse(dict(validation, is_valid=False, issues=changed + validation["issues"]),
                                status_code=422)
    if any(issue["type"] == "PRICE_CHANGED" for issue in validation["issues"]):
        return JSONResponse(validation, status_code=422)
    failures = reservation_failures(db, validation["cart"]["items"])
    if failures:
        fail(409, "RESERVE_FAILED", "Could not reserve all items", failed_items=failures)
    if not validation["is_valid"]:
        return JSONResponse(validation, status_code=422)
    items = [
        {field: item[field] for field in ("sku_id", "product_id", "product_title", "name", "sku_code", "quantity",
                                         "unit_price", "line_total")}
        | {"image_url": item["image"]["url"] if "image" in item else None}
        for item in validation["cart"]["items"]
    ]
    order_id, now = identifier(), timestamp()
    try:
        stock_items = [InventoryItem.model_validate(item) for item in items]
        reserve_key = scoped_key if not existing else f"{scoped_key}:{order_id}"
        request.app.state.b2b.reserve(db, order_id, reserve_key, stock_items)
    except B2BUnavailable:
        fail(503, "B2B_UNAVAILABLE", "Stock service is temporarily unavailable")
    except HTTPException as error:
        if error.status_code != 409:
            raise
        fail(409, "RESERVE_FAILED", "Could not reserve all items",
             failed_items=error.detail["details"].get("failed_items", [error.detail["details"]]))
    subtotal = sum(item["line_total"] for item in items)
    order = dict(
        id=order_id, number=order_id[:8].upper(), buyer_id=buyer, status="CREATED",
        status_history=[{"status": "CREATED", "changed_at": now}], items=items,
        subtotal=subtotal, delivery_cost=0, total=subtotal, address=without_buyer(address),
        payment_method=without_buyer(payment), comment=body.comment, cancel_reason=None,
        created_at=now, paid_at=now, delivered_at=None,
    )
    set_status(order, "PAID")
    db.save("orders", order_id, order)
    db.save("checkout_keys", scoped_key, {
        "id": order_id, "payload": payload, "expires_at": (instant + timedelta(hours=1)).isoformat(),
    })
    db.remove("carts", "buyer:" + buyer)
    return order_view(order)


@router.get("/orders")
def orders(request: Request, db: DB, status: str | None = None,
           limit: Annotated[int, Query(ge=1, le=100)] = 20,
           offset: Annotated[int, Query(ge=0)] = 0):
    buyer = principal(request, "buyer")
    items = [order_view(order) for order in db.all("orders") if order["buyer_id"] == buyer
             and (status is None or order["status"] == status)]
    return page(sorted(items, key=lambda order: order["created_at"], reverse=True), limit, offset)


@router.get("/orders/{order_id}")
def order_details(order_id: str, request: Request, db: DB):
    return order_view(owned(db, "orders", order_id, principal(request, "buyer")))


def cancel_order(db, order, gateway, reason):
    stock_items = [InventoryItem.model_validate(item) for item in order["items"]]
    db.connection.execute("SAVEPOINT cancel_stock")
    try:
        gateway.unreserve(db, order["id"], stock_items)
    except (B2BUnavailable, sqlite3.OperationalError):
        db.connection.execute("ROLLBACK TO cancel_stock")
        if order["status"] != "CANCEL_PENDING":
            set_status(order, "CANCEL_PENDING", reason)
    else:
        set_status(order, "CANCELLED", reason)
    finally:
        db.connection.execute("RELEASE cancel_stock")
    order["cancel_reason"] = reason
    return db.save("orders", order["id"], order)


@router.post("/orders/{order_id}/cancel")
def cancel(order_id: str, request: Request, db: DB, body: Cancellation = Cancellation()):
    order = owned(db, "orders", order_id, principal(request, "buyer"))
    if order["status"] not in {"CREATED", "PAID", "ASSEMBLING", "DELIVERING"}:
        fail(409, "CANCEL_NOT_ALLOWED", "This order cannot be cancelled", current_status=order["status"])
    order = cancel_order(db, order, request.app.state.b2b, order["cancel_reason"] or body.reason)
    return order_view(order)
