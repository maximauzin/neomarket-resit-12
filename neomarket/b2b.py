import json
import re
from collections import Counter
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field, StrictBool, field_validator, model_validator

from .api import attributes, fail, page, principal, service, store
from .storage import identifier, timestamp

router = APIRouter(prefix="/api/v1")
service_only = [Depends(service)]
DB = Annotated[object, Depends(store, scope="function")]
RFC3339_DATE_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[Zz]|[+-][0-9]{2}:[0-9]{2})"
)


class Image(BaseModel):
    url: str
    ordering: int = 0


class Characteristic(BaseModel):
    name: str
    value: str


class ProductCreate(BaseModel):
    title: str = Field(min_length=1, max_length=255)
    description: str = Field(min_length=1, max_length=5000)
    category_id: UUID
    slug: str | None = None
    images: list[Image] = Field(default_factory=list)
    characteristics: list[Characteristic] = Field(default_factory=list)


class ProductUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=255)
    description: str | None = Field(default=None, min_length=1)
    category_id: str | None = None
    characteristics: list[Characteristic] | None = None


class SKUCreate(BaseModel):
    product_id: UUID
    name: str = Field(min_length=1, max_length=255)
    price: int = Field(ge=0)
    discount: int = Field(default=0, ge=0)
    cost_price: int | None = None
    article: str | None = None
    images: list[Image] = Field(default_factory=list)
    characteristics: list[Characteristic] = Field(default_factory=list)


class SKUUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    price: int | None = Field(default=None, ge=0)
    discount: int | None = Field(default=None, ge=0)
    cost_price: int | None = Field(default=None, ge=0)
    article: str | None = None
    characteristics: list[Characteristic] | None = None


class ProductIDs(BaseModel):
    product_ids: list[str] = Field(max_length=100)


class InventoryItem(BaseModel):
    sku_id: str
    quantity: int = Field(gt=0)


class InventoryOrder(BaseModel):
    order_id: str
    items: list[InventoryItem] = Field(min_length=1)


class Reserve(InventoryOrder):
    idempotency_key: str = Field(min_length=1)


class FieldReport(BaseModel):
    field_name: str
    sku_id: UUID | None = None
    comment: str


class Decision(BaseModel):
    idempotency_key: UUID
    product_id: UUID
    event_type: Literal["MODERATED", "BLOCKED"]
    moderator_id: UUID | None = None
    moderator_comment: str | None = None
    blocking_reason_id: UUID | None = None
    hard_block: StrictBool = False
    field_reports: list[FieldReport] | None = None
    occurred_at: AwareDatetime

    @field_validator("occurred_at", mode="before")
    @classmethod
    def require_date_time_string(cls, value):
        if not isinstance(value, str) or not RFC3339_DATE_TIME.fullmatch(value):
            raise ValueError("Expected an RFC 3339 date-time")
        return value

    @model_validator(mode="after")
    def require_blocking_reason(self):
        if self.event_type == "BLOCKED" and self.blocking_reason_id is None:
            raise ValueError("Blocking reason is required")
        return self


def stamped(items):
    return [dict(item, id=identifier()) for item in items]


def product_skus(db, product):
    return [db.get("skus", key) for key in product["sku_ids"]]


def seller_product(db, seller, product_id, *, modify=False):
    product = db.get("products", product_id)
    if not product or product["seller_id"] != seller or product["deleted"]:
        fail(404, "NOT_FOUND", "Product not found")
    if modify and product["status"] == "HARD_BLOCKED":
        fail(403, "HARD_BLOCKED", "Product is permanently blocked")
    return product


def seller_view(db, product, *, detail=True):
    excluded = {"sku_ids", "revision"}
    if detail:
        excluded.update(("blocking_reason_id", "moderator_comment"))
    else:
        excluded.update(("blocked", "blocking_reason", "field_reports"))
    data = {key: value for key, value in product.items() if key not in excluded}
    if data.get("blocking_reason"):
        reason = data["blocking_reason"]
        data["blocking_reason"] = dict(reason, comment=reason.get("comment") or "")
    return dict(data, skus=product_skus(db, product))


def public_sku(sku):
    return {key: sku[key] for key in ("id", "product_id", "name", "price", "discount",
            "stock_quantity", "active_quantity", "article", "images", "characteristics")}


def public_view(db, product):
    data = {key: product[key] for key in ("id", "seller_id", "category_id", "title", "slug",
            "description", "status", "images", "characteristics", "created_at", "updated_at")}
    return dict(data, skus=[public_sku(sku) for sku in product_skus(db, product)])


def publish_product(db, event_type, product, previous=None):
    from .moderation import receive_product

    payload = {"product_id": product["id"]}
    if event_type != "PRODUCT_DELETED":
        payload.update(
            seller_id=product["seller_id"], category_id=product["category_id"],
            json_after=public_view(db, product),
        )
    if event_type == "PRODUCT_EDITED":
        payload["json_before"] = previous
    event = db.event(event_type, payload)
    receive_product(db, event)


def check_category(db, category_id):
    if not category_id or db.get("categories", category_id) is None:
        fail(400, "INVALID_CATEGORY", "An existing category is required")


@router.post("/products", status_code=201)
def create_product(body: ProductCreate, request: Request, db: DB):
    seller = principal(request, "seller")
    data = body.model_dump(mode="json")
    check_category(db, data["category_id"])
    key, now = identifier(), timestamp()
    slug = body.slug or re.sub(r"[^\w]+", "-", body.title.lower()).strip("-") or "product"
    if body.slug and any(p["slug"] == body.slug for p in db.all("products")):
        fail(409, "SLUG_EXISTS", "Product slug is already in use")
    db.save("products", key, product := dict(
        data, id=key, seller_id=seller, created_at=now, updated_at=now,
        slug=slug if body.slug else f"{slug}-{key[:8]}",
        images=stamped(data["images"]), characteristics=stamped(data["characteristics"]),
        status="CREATED", deleted=False, blocked=False, blocking_reason=None,
        blocking_reason_id=None, moderator_comment=None, field_reports=[], sku_ids=[], revision=0,
    ))
    return seller_view(db, product, detail=False)


@router.get("/products/{product_id}")
def get_product(product_id: str, request: Request, db: DB):
    if request.headers.get("X-Service-Key"):
        service(request)
        product = db.get("products", product_id)
        if not product or product["deleted"]:
            fail(404, "NOT_FOUND", "Product not found")
        return public_view(db, product)
    return seller_view(db, seller_product(db, principal(request, "seller"), product_id))


@router.patch("/products/{product_id}")
def update_product(product_id: str, body: ProductUpdate, request: Request, db: DB):
    product = seller_product(db, principal(request, "seller"), product_id, modify=True)
    previous = public_view(db, product)
    changes = body.model_dump(exclude_none=True)
    if "category_id" in changes:
        check_category(db, changes["category_id"])
    if "characteristics" in changes:
        changes["characteristics"] = stamped(changes["characteristics"])
    product.update(changes, updated_at=timestamp(), revision=product["revision"] + 1)
    if product["sku_ids"]:
        product["status"] = "ON_MODERATION"
    db.save("products", product_id, product)
    if product["sku_ids"]:
        publish_product(db, "PRODUCT_EDITED", product, previous)
    return seller_view(db, product)


@router.delete("/products/{product_id}", status_code=204)
def delete_product(product_id: str, request: Request, db: DB):
    product = seller_product(db, principal(request, "seller"), product_id, modify=True)
    product.update(deleted=True, updated_at=timestamp())
    db.save("products", product_id, product)
    publish_product(db, "PRODUCT_DELETED", product)


@router.post("/skus", status_code=201)
def create_sku(body: SKUCreate, request: Request, db: DB):
    from .moderation import ticket_for_product

    data = body.model_dump(mode="json")
    product_id = data["product_id"]
    product = seller_product(db, principal(request, "seller"), product_id, modify=True)
    if body.discount > body.price:
        fail(400, "INVALID_DISCOUNT", "Discount exceeds price")
    needs_review = product["status"] in {"MODERATED", "BLOCKED"}
    first = not product["sku_ids"] and product["status"] == "CREATED"
    ticket = ticket_for_product(db, product_id) if first or product["status"] == "ON_MODERATION" else None
    replacing = first and ticket is not None
    resets_claim = ticket is not None and ticket["status"] == "IN_REVIEW"
    previous = public_view(db, product) if needs_review or replacing or resets_claim else None
    key, now = identifier(), timestamp()
    sku = db.save("skus", key, dict(data, id=key, created_at=now, updated_at=now,
        article=body.article or key, images=stamped(data["images"]),
        characteristics=stamped(data["characteristics"]), stock_quantity=0,
        active_quantity=0, reserved_quantity=0))
    product["sku_ids"].append(key)
    product["updated_at"] = now
    if first or needs_review:
        product["status"] = "ON_MODERATION"
    db.save("products", product_id, product)
    if needs_review or replacing or resets_claim:
        publish_product(db, "PRODUCT_EDITED", product, previous)
    elif first:
        publish_product(db, "PRODUCT_CREATED", product)
    elif ticket is not None and ticket["status"] == "PENDING":
        ticket.update(json_after=public_view(db, product), updated_at=now, revision=ticket["revision"] + 1)
        db.save("tickets", ticket["id"], ticket)
    return sku


@router.get("/products/{product_id}/skus")
def list_skus(product_id: str, request: Request, db: DB):
    return product_skus(db, seller_product(db, principal(request, "seller"), product_id))


def seller_sku(db, request, sku_id):
    seller = principal(request, "seller")
    sku = db.get("skus", sku_id)
    if not sku:
        fail(404, "NOT_FOUND", "SKU not found")
    return sku, seller_product(db, seller, sku["product_id"], modify=True)


@router.patch("/skus/{sku_id}")
def update_sku(sku_id: str, body: SKUUpdate, request: Request, db: DB):
    sku, product = seller_sku(db, request, sku_id)
    previous = public_view(db, product)
    changes = body.model_dump(exclude_none=True)
    if "characteristics" in changes:
        changes["characteristics"] = stamped(changes["characteristics"])
    sku.update(changes, updated_at=timestamp())
    if sku["discount"] > sku["price"]:
        fail(400, "INVALID_DISCOUNT", "Discount exceeds price")
    db.save("skus", sku_id, sku)
    if set(changes) - {"cost_price"}:
        product.update(status="ON_MODERATION", updated_at=timestamp())
        db.save("products", product["id"], product)
        publish_product(db, "PRODUCT_EDITED", product, previous)
    return sku


@router.delete("/skus/{sku_id}", status_code=204)
def delete_sku(sku_id: str, request: Request, db: DB):
    sku, product = seller_sku(db, request, sku_id)
    if sku["reserved_quantity"]:
        fail(409, "ACTIVE_RESERVATIONS", "SKU has active reservations")
    previous = public_view(db, product)
    db.remove("skus", sku_id)
    product["sku_ids"].remove(sku_id)
    product.update(status="ON_MODERATION" if product["sku_ids"] else "CREATED", updated_at=timestamp())
    db.save("products", product["id"], product)
    publish_product(db, "PRODUCT_EDITED", product, previous)


def published(product):
    return product and not product["deleted"] and product["status"] == "MODERATED"


def visible(db, product):
    return published(product) and any(
        sku["active_quantity"] > 0 for sku in product_skus(db, product)
    )


def final_price(sku):
    return sku["price"] - sku["discount"]


def service_catalog(db, *, category_id=None, search=None, min_price=None, max_price=None,
                    seller_id=None, filters=None, sort="created_desc"):
    if sort not in {"price_asc", "price_desc", "created_desc", "popular", "rating", "discount_desc"}:
        fail(400, "INVALID_SORT", "Unsupported sort")
    products = []
    for product in db.all("products"):
        if not visible(db, product):
            continue
        if category_id and product["category_id"] != category_id:
            continue
        if seller_id and product["seller_id"] != seller_id:
            continue
        if search and search.casefold() not in (product["title"] + " " + product["description"]).casefold():
            continue
        stocked = [sku for sku in product_skus(db, product) if sku["active_quantity"] > 0]
        lowest = min(final_price(sku) for sku in stocked)
        if (min_price is not None and lowest < min_price) or (max_price is not None and lowest > max_price):
            continue
        values = attributes(product["characteristics"])
        if filters and any(values.get(key) not in choices for key, choices in filters.items()):
            continue
        products.append(dict(
            public_view(db, product), min_price=lowest, rating=product.get("rating") or 0,
            popularity=product.get("popularity") or 0, max_discount=max(sku["discount"] for sku in stocked),
        ))
    sort_key = {"price_asc": "min_price", "price_desc": "min_price",
                "created_desc": "created_at", "popular": "popularity",
                "rating": "rating", "discount_desc": "max_discount"}[sort]
    return sorted(products, key=lambda product: (product[sort_key], product["created_at"], product["id"]),
                  reverse=sort != "price_asc")


def filter_values(data):
    if not isinstance(data, dict):
        fail(400, "INVALID_FILTERS", "Expected a filter object")
    result = {}
    for key, values in data.items():
        values = values if isinstance(values, list) else [values]
        result[key] = {str(value) for value in values}
    return result


@router.get("/public/products", dependencies=service_only)
def public_products(request: Request, db: DB, category_id: str | None = None, search: str | None = None,
                    min_price: Annotated[int | None, Query(ge=0)] = None,
                    max_price: Annotated[int | None, Query(ge=0)] = None,
                    seller_id: str | None = None, filters: str | None = None,
                    sort: str = "created_desc", limit: Annotated[int, Query(ge=1, le=100)] = 20,
                    offset: Annotated[int, Query(ge=0)] = 0):
    try:
        selected = filter_values(json.loads(filters)) if filters else {}
    except ValueError:
        fail(400, "INVALID_FILTERS", "Invalid filter JSON")
    prefix = "filters["
    params = request.query_params
    selected.update(filter_values({
        key[len(prefix):-1]: params.getlist(key)
        for key in params if key.startswith(prefix) and key.endswith("]")
    }))
    products = service_catalog(db, category_id=category_id, search=search,
        min_price=min_price, max_price=max_price, seller_id=seller_id, filters=selected, sort=sort)
    items = [
        {key: p[key] for key in ("id", "title", "slug", "status", "category_id", "min_price", "created_at")}
        | {"cover_image": p["images"][0]["url"] if p["images"] else None}
        for p in products
    ]
    return page(items, limit, offset)


@router.post("/public/products/batch", dependencies=service_only)
def batch_products(body: ProductIDs, db: DB):
    products = [db.get("products", key) for key in dict.fromkeys(body.product_ids)]
    return [public_view(db, product) for product in products if visible(db, product)]


@router.get("/public/products/{product_id}", dependencies=service_only)
def public_product(product_id: str, db: DB):
    product = db.get("products", product_id)
    if not published(product) or not product["sku_ids"]:
        fail(404, "NOT_FOUND", "Product not found")
    return public_view(db, product)


@router.get("/public/skus/{sku_id}", dependencies=service_only)
def get_public_sku(sku_id: str, db: DB):
    sku = db.get("skus", sku_id)
    product = sku and db.get("products", sku["product_id"])
    if not product or product["deleted"] or product["status"] != "MODERATED":
        fail(404, "NOT_FOUND", "SKU not found")
    return public_sku(sku)


def item_quantities(items):
    quantities = Counter()
    for item in items:
        quantities[item.sku_id] += item.quantity
    return dict(quantities)


def publish_to_b2c(db, event_type, payload):
    from .b2c import receive_b2b_event

    receive_b2b_event(db, db.event(event_type, payload))


def reserve_stock(db, order_id, key, items):
    quantities = item_quantities(items)
    previous = db.get("reservation_keys", key)
    reservation = db.get("reservations", order_id)
    if previous or reservation:
        if not reservation or (previous and previous["order_id"] != order_id) or reservation["quantities"] != quantities:
            fail(409, "RESERVATION_CONFLICT", "Reservation has different items or order")
        if reservation["status"] != "RESERVED":
            fail(409, "RESERVATION_CLOSED", "Reservation has already been released")
        db.save("reservation_keys", key, {"order_id": order_id})
        return reservation["response"]
    skus = {key: db.get("skus", key) for key in quantities}
    failed = []
    for sku_id, quantity in quantities.items():
        sku = skus[sku_id]
        product = sku and db.get("products", sku["product_id"])
        available = sku["active_quantity"] if product and not product["deleted"] and product["status"] == "MODERATED" else 0
        if available < quantity:
            failed.append({"sku_id": sku_id, "requested": quantity, "available": available})
    if failed:
        fail(409, "INSUFFICIENT_STOCK", "Unable to reserve SKU", failed_items=failed)
    now = timestamp()
    for sku_id, quantity in quantities.items():
        sku = skus[sku_id]
        sku["active_quantity"] -= quantity
        sku["reserved_quantity"] += quantity
        sku["updated_at"] = now
        db.save("skus", sku_id, sku)
        if sku["active_quantity"] == 0:
            publish_to_b2c(db, "SKU_OUT_OF_STOCK", {
                "sku_id": sku_id, "product_id": sku["product_id"], "available_quantity": 0,
            })
    response = {"order_id": order_id, "status": "RESERVED", "reserved_at": now}
    db.save("reservations", order_id, {"status": "RESERVED", "quantities": quantities, "response": response})
    db.save("reservation_keys", key, {"order_id": order_id})
    return response


def release_stock(db, order_id, items):
    reservation = db.get("reservations", order_id)
    quantities = item_quantities(items)
    if not reservation or reservation["quantities"] != quantities:
        fail(409, "RESERVATION_CONFLICT", "Reservation does not match")
    if reservation["status"] == "UNRESERVED":
        return reservation["response"]
    now = timestamp()
    for sku_id, quantity in quantities.items():
        sku = db.get("skus", sku_id)
        was_out_of_stock = sku["active_quantity"] == 0
        sku["active_quantity"] += quantity
        sku["reserved_quantity"] -= quantity
        sku["updated_at"] = now
        db.save("skus", sku_id, sku)
        if was_out_of_stock:
            publish_to_b2c(db, "SKU_BACK_IN_STOCK", {
                "sku_id": sku_id, "product_id": sku["product_id"],
                "available_quantity": sku["active_quantity"],
            })
    response = {"order_id": order_id, "status": "UNRESERVED", "processed_at": now}
    db.save("reservations", order_id, dict(reservation, status="UNRESERVED", response=response))
    return response


@router.post("/inventory/reserve", dependencies=service_only)
def reserve(body: Reserve, db: DB):
    return reserve_stock(db, body.order_id, body.idempotency_key, body.items)


@router.post("/inventory/unreserve", dependencies=service_only)
def unreserve(body: InventoryOrder, db: DB):
    return release_stock(db, body.order_id, body.items)


def apply_decision(db, event):
    reason_id = event.get("blocking_reason_id")
    if event["event_type"] == "BLOCKED" and not reason_id:
        fail(400, "REASON_REQUIRED", "Blocking reason is required")
    key = event["idempotency_key"]
    if db.get("b2b_inbox", key):
        return
    product = db.get("products", event["product_id"])
    if not product or product["deleted"]:
        fail(404, "NOT_FOUND", "Product not found")
    db.save("b2b_inbox", key, event)
    if product["status"] == "HARD_BLOCKED":
        return
    if event["event_type"] == "MODERATED":
        product.update(status="MODERATED", blocked=False, blocking_reason=None,
                       blocking_reason_id=None, field_reports=[], moderator_comment=None)
        event_type = "PRODUCT_AVAILABLE"
    else:
        reason = db.get("reasons", reason_id) or {"title": reason_id}
        product.update(status="HARD_BLOCKED" if event["hard_block"] else "BLOCKED",
            blocked=True, blocking_reason={"id": reason_id, "title": reason["title"],
            "comment": event.get("moderator_comment") or ""}, blocking_reason_id=reason_id,
            field_reports=event.get("field_reports") or [], moderator_comment=event.get("moderator_comment"))
        event_type = "PRODUCT_BLOCKED"
    product["updated_at"] = timestamp()
    db.save("products", product["id"], product)
    payload = {"product_id": product["id"], "hard_block": product["status"] == "HARD_BLOCKED"}
    if event_type == "PRODUCT_BLOCKED":
        publish_to_b2c(db, event_type, payload)
    else:
        db.event(event_type, payload)


@router.post("/moderation/events", status_code=204, dependencies=service_only)
def moderation_event(body: Decision, db: DB):
    apply_decision(db, body.model_dump(mode="json"))
    return Response(status_code=204)
