from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from conftest import B2B, MOD, SERVICE, actor
from neomarket import moderation
from neomarket.main import HARD_REASON, SOFT_REASON
from neomarket.storage import timestamp


def incoming(market, product, event_type, **fields):
    event = {
        "event_type": event_type, "idempotency_key": str(uuid4()), "occurred_at": timestamp(),
        "payload": {"product_id": product["id"]} | fields,
    }
    market.call("POST", MOD + "/b2b/events", SERVICE, 202, json=event)


def test_approve_transitions_to_moderated_and_emits_event(market):
    product = market.product()
    market.sku(product)
    approved = market.approve(market.claim())
    assert approved["status"] == "APPROVED"
    assert market.get_product(product)["status"] == "MODERATED"
    assert any(event["event_type"] == "MODERATED" and event["product_id"] == product["id"]
               for event in market.records("events"))


def test_approve_others_card_returns_403(market):
    market.sku(market.product())
    market.approve(market.claim(), 403, actor("moderator")[1])


def test_edited_ticket_returns_to_queue_and_can_be_approved_again(market):
    product = market.product()
    market.sku(product)
    ticket = market.claim()
    market.call("PATCH", B2B + f"/products/{product['id']}", market.seller, json={"title": "Edited"})
    market.approve(ticket, 409)
    pending = market.call("GET", MOD + f"/tickets/{ticket['id']}", market.moderator)
    assert pending["status"] == "PENDING" and pending["assigned_moderator_id"] is None
    assert pending["claimed_at"] is None and pending["claim_expires_at"] is None
    updated = market.claim()
    assert updated["id"] == ticket["id"] and updated["json_after"]["title"] == "Edited"
    assert market.approve(updated)["status"] == "APPROVED"


def test_adding_sku_after_claim_invalidates_review_and_updates_snapshot(market):
    product = market.product()
    first = market.sku(product)
    ticket = market.claim()
    second = market.sku(product)
    market.approve(ticket, 409)
    updated = market.claim()
    assert updated["id"] == ticket["id"]
    assert [sku["id"] for sku in updated["json_before"]["skus"]] == [first["id"]]
    assert [sku["id"] for sku in updated["json_after"]["skus"]] == [first["id"], second["id"]]
    assert market.approve(updated)["status"] == "APPROVED"


def test_replacing_only_sku_refreshes_ticket_snapshot_before_approval(market):
    product = market.product()
    first = market.sku(product)
    ticket = market.claim()
    market.call("DELETE", B2B + f"/skus/{first['id']}", market.seller, 204)
    market.approve(ticket, 409)
    replacement = market.sku(product)
    updated = market.claim()
    assert updated["id"] == ticket["id"]
    assert [sku["id"] for sku in updated["json_after"]["skus"]] == [replacement["id"]]
    assert market.approve(updated)["status"] == "APPROVED"
    assert market.get_product(product)["status"] == "MODERATED"


@pytest.mark.parametrize("action,body", [("approve", {}), ("block", {"blocking_reason_ids": [HARD_REASON]})])
@pytest.mark.parametrize("elapsed,status", [(29, 200), (30, 409)])
def test_decision_obeys_thirty_minute_claim(market, monkeypatch, action, body, elapsed, status):
    market.sku(market.product())
    ticket = market.claim()
    claimed_at = datetime.fromisoformat(ticket["claimed_at"])
    assert datetime.fromisoformat(ticket["claim_expires_at"]) - claimed_at == timedelta(minutes=30)
    monkeypatch.setattr(moderation, "timestamp", lambda: (claimed_at + timedelta(minutes=elapsed)).isoformat())
    market.call("POST", MOD + f"/tickets/{ticket['id']}/{action}", market.moderator, status, json=body)


def test_approve_without_sku_returns_409(market):
    product = market.product()
    incoming(market, product, "PRODUCT_CREATED", seller_id=market.seller_id, json_after={})
    assert market.approve(market.claim(), 409)["code"] == "NO_SKUS"


def block_product(market):
    product = market.product()
    sku = market.sku(product)
    ticket = market.claim()
    result = market.call("POST", MOD + f"/tickets/{ticket['id']}/block", market.moderator,
                         json={"blocking_reason_ids": [HARD_REASON], "comment": "Counterfeit"})
    return product, sku, ticket, result


def test_hard_block_transitions_to_terminal_and_emits_event(market):
    product, _, ticket, result = block_product(market)
    assert result["status"] == market.get_product(product)["status"] == "HARD_BLOCKED"
    market.approve(ticket, 409)
    assert any(event["event_type"] == "BLOCKED" for event in market.records("events"))


def test_hard_block_event_carries_hard_block_true(market):
    product, _, _, _ = block_product(market)
    [event] = [event for event in market.records("events") if event["event_type"] == "BLOCKED"]
    assert event["hard_block"] is True
    assert event["product_id"] == product["id"] and event["blocking_reason_id"] == HARD_REASON


def test_hard_block_preserves_reasons_and_report_severity(market):
    product = market.product()
    market.sku(product)
    ticket = market.claim()
    path = MOD + f"/tickets/{ticket['id']}"
    reports = [
        {"field_path": "title", "message": "A" * 1000, "severity": "WARNING"},
        {"field_path": "description", "message": "Incorrect", "severity": "ERROR"},
    ]
    body = {"blocking_reason_ids": [SOFT_REASON, HARD_REASON], "comment": "A" * 2000, "field_reports": reports}
    for invalid in (
        dict(body, comment="A" * 2001),
        dict(body, field_reports=[dict(reports[0], message="A" * 1001)]),
    ):
        error = market.call("POST", path + "/block", market.moderator, 400, json=invalid)
        assert error["code"] == "INVALID_REQUEST" and error["message"]
        assert market.call("GET", path, market.moderator)["status"] == "IN_REVIEW"
    assert not any(event["event_type"] == "BLOCKED" for event in market.records("events"))
    assert market.call("POST", path + "/block", market.moderator, json=body)["status"] == "HARD_BLOCKED"
    detail = market.call("GET", path, market.moderator)
    assert detail["decision_comment"] == body["comment"] and detail["field_reports"] == reports
    assert [reason["id"] for reason in detail["blocking_reasons"]] == body["blocking_reason_ids"]
    [event] = [item for item in market.records("events") if item["event_type"] == "BLOCKED"]
    assert event["blocking_reason_ids"] == body["blocking_reason_ids"]
    assert event["moderation_field_reports"] == reports


def test_any_modify_on_hard_blocked_returns_403(market):
    product, sku, _, _ = block_product(market)
    for path in (f"/products/{product['id']}", f"/skus/{sku['id']}"):
        market.call("PATCH", B2B + path, market.seller, 403, json={})
        market.call("DELETE", B2B + path, market.seller, 403)


def test_seller_receives_explicit_and_snapshot_sku_reports(market):
    product = market.product()
    first, second = market.sku(product), market.sku(product)
    ticket = market.claim()
    reports = [
        {"field_path": "title", "message": "Product title"},
        {"field_path": "sku_price", "sku_id": first["id"], "message": "First variant price"},
        {"field_path": "skus[1].images[0]", "message": "Second variant image"},
    ]
    market.call("POST", MOD + f"/tickets/{ticket['id']}/block", market.moderator,
                json={"blocking_reason_ids": [SOFT_REASON], "field_reports": reports})
    seller_reports = market.get_product(product)["field_reports"]
    assert [r["sku_id"] for r in seller_reports] == [None, first["id"], second["id"]]


@pytest.mark.parametrize("snapshot", [{}, {"skus": None}, {"skus": [{}]}, {"skus": [None]}, {"skus": [{"id": "bad"}]}])
def test_hard_block_succeeds_when_snapshot_cannot_resolve_sku(market, snapshot):
    product = market.product()
    market.sku(product)
    incoming(market, product, "PRODUCT_EDITED", seller_id=market.seller_id, json_after=snapshot)
    ticket = market.claim()
    result = market.call("POST", MOD + f"/tickets/{ticket['id']}/block", market.moderator, json={
        "blocking_reason_ids": [HARD_REASON],
        "field_reports": [{"field_path": "skus[0].images[0]", "message": "Invalid image"}],
    })
    seller_card = market.get_product(product)
    assert result["status"] == seller_card["status"] == "HARD_BLOCKED"
    assert seller_card["field_reports"] == [
        {"sku_id": None, "field_name": "skus[0].images[0]", "comment": "Invalid image"},
    ]


def test_edited_event_on_hard_blocked_is_ignored(market):
    product, _, _, _ = block_product(market)
    before = market.records("tickets")
    incoming(market, product, "PRODUCT_EDITED", seller_id=market.seller_id, json_after={"title": "Edit"})
    assert market.records("tickets") == before


def test_deleted_event_removes_hard_blocked(market):
    product, _, ticket, _ = block_product(market)
    incoming(market, product, "PRODUCT_DELETED")
    incoming(market, product, "PRODUCT_EDITED", seller_id=market.seller_id, json_after={"title": "Late edit"})
    market.call("GET", MOD + f"/tickets/{ticket['id']}", market.moderator, 404)
    market.call("POST", MOD + "/queue/claim", market.moderator, 204)
