from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from server import paddle_billing as pb
from server.paddle_billing import PlanChangeRequest

PRO_M = "pri_01m8wk3v7776ydwv6xdjnwqzzh"
PRO_Y = "pri_01m8wk3vcczg0vx52c6w1gq6zg"
STARTER_M = "pri_01m8wk3tm9qa26tvq0e2edcp8x"
DESIGNER_M = "pri_01m8wk3w4yq2ynk9qbe0t74nbz"


def _sub(price_id: str, **extra) -> dict:
    return {
        "id": "sub_1",
        "status": "active",
        "customer_id": "ctm_1",
        "next_billed_at": "2027-01-03T11:48:29Z",
        "scheduled_change": None,
        "items": [{"price": {"id": price_id, "unit_price": {"amount": "3999", "currency_code": "USD"}}}],
        "custom_data": {"rc_user_id": "user-1", "source": "paddle"},
        **extra,
    }


@pytest.fixture(autouse=True)
def sandbox(monkeypatch):
    monkeypatch.setenv("PADDLE_API_KEY", "pdl_sdbx_apikey_test")
    monkeypatch.delenv("PADDLE_ENVIRONMENT", raising=False)


def test_environment_is_inferred_from_key(monkeypatch):
    assert pb.paddle_environment() == "sandbox"
    monkeypatch.setenv("PADDLE_API_KEY", "pdl_live_apikey_test")
    assert pb.paddle_environment() == "live"


@pytest.mark.parametrize(
    "current,target,expected",
    [
        (("Pro", "monthly"), ("Designer", "monthly"), "now"),
        (("Pro", "monthly"), ("Starter", "yearly"), "renewal"),
        (("Pro", "monthly"), ("Pro", "yearly"), "now"),
        (("Pro", "yearly"), ("Pro", "monthly"), "renewal"),
        (("Starter", "yearly"), ("Designer", "monthly"), "now"),
    ],
)
def test_change_timing(current, target, expected):
    assert pb.change_timing(current, target) == expected


def test_resolve_change_picks_price_and_timing():
    assert pb._resolve_change(_sub(PRO_M), PlanChangeRequest(plan="Designer", cycle="monthly")) == (DESIGNER_M, "now")
    assert pb._resolve_change(_sub(PRO_M), PlanChangeRequest(plan="Starter", cycle="monthly")) == (STARTER_M, "renewal")


def test_resolve_change_rejects_same_plan_and_scheduled_cancel():
    with pytest.raises(HTTPException) as same:
        pb._resolve_change(_sub(PRO_M), PlanChangeRequest(plan="Pro", cycle="monthly"))
    assert same.value.status_code == 400
    with pytest.raises(HTTPException) as cancelled:
        pb._resolve_change(_sub(PRO_M, scheduled_change={"action": "cancel"}), PlanChangeRequest(plan="Designer", cycle="monthly"))
    assert cancelled.value.status_code == 409


def test_custom_data_keeps_revenuecat_keys():
    data = pb._custom_data_with(_sub(PRO_M), STARTER_M)
    assert data["rc_user_id"] == "user-1" and data[pb.PENDING_PRICE_KEY] == STARTER_M
    cleared = pb._custom_data_with({"custom_data": data}, None)
    assert cleared == {"rc_user_id": "user-1", "source": "paddle"}


def test_summary_reports_pending_downgrade():
    sub = _sub(PRO_M)
    sub["custom_data"][pb.PENDING_PRICE_KEY] = STARTER_M
    summary = pb._summary(sub)
    assert summary["plan"] == "Pro" and summary["cycle"] == "monthly"
    assert summary["pendingChange"] == {"plan": "Starter", "cycle": "monthly", "effectiveAt": sub["next_billed_at"]}


def test_worker_applies_only_due_pending_changes(monkeypatch):
    soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    later = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
    due = _sub(PRO_M, id="sub_due", next_billed_at=soon)
    due["custom_data"][pb.PENDING_PRICE_KEY] = STARTER_M
    not_due = _sub(PRO_Y, id="sub_later", next_billed_at=later)
    not_due["custom_data"][pb.PENDING_PRICE_KEY] = PRO_M
    plain = _sub(PRO_M, id="sub_plain", next_billed_at=soon)
    calls = []

    def fake_request(method, path, *, json=None, params=None):
        calls.append((method, path, json))
        if method == "GET":
            return {"data": [due, not_due, plain], "meta": {"pagination": {"has_more": False}}}
        return {"data": {}}

    monkeypatch.setattr(pb, "_request", fake_request)
    assert pb.process_due_plan_changes() == 1
    patch = [c for c in calls if c[0] == "PATCH"]
    assert len(patch) == 1 and patch[0][1] == "/subscriptions/sub_due"
    body = patch[0][2]
    assert body["items"] == [{"price_id": STARTER_M, "quantity": 1}]
    assert body["proration_billing_mode"] == "do_not_bill"
    assert pb.PENDING_PRICE_KEY not in body["custom_data"] and body["custom_data"]["rc_user_id"] == "user-1"


def test_live_catalog_maps_every_plan_and_pack():
    from server.credit_packs import CREDIT_PACKS
    from server.paddle_catalog import PADDLE_PLAN_PRICES, paddle_tier, price_plan

    live = PADDLE_PLAN_PRICES["live"]
    assert len(live) == 6
    for (tier, cycle), price_id in live.items():
        assert paddle_tier(price_id) == tier
        assert price_plan(price_id) == (tier, cycle)
    live_pack_prices = {
        "pri_01m8ybce687vva94xve40kz7hn",
        "pri_01m8ybcev5r1d1kjbbrze7x9ga",
        "pri_01m8ybcf6hvfyf43jfgspsrkmb",
        "pri_01m8ybcfqyt5en43xx2bhbb83b",
    }
    mapped = {alias for pack in CREDIT_PACKS for alias in pack["aliases"]} & live_pack_prices
    assert mapped == live_pack_prices
