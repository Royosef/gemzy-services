"""In-app plan management for web subscriptions billed by Paddle (via RevenueCat).

Paddle's customer portal can cancel and update payment details, but it can't change
plans, so the web app manages plans through these endpoints instead:

- upgrades (higher tier, or monthly -> yearly) apply immediately, prorated, charged now;
- downgrades (lower tier, or yearly -> monthly) are scheduled for the next renewal. Paddle
  can't schedule a price change, so the pending price is kept in the subscription's
  ``custom_data`` and a worker applies it shortly before the renewal;
- cancel/resume use Paddle's scheduled cancellation at the end of the period;
- the portal link is an authenticated customer-portal session (no email sign-in).

RevenueCat sees every change through Paddle's webhooks and notifies our RevenueCat
webhook, which stays the source of truth for plan and credits.
"""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from .auth import get_current_user
from .paddle_catalog import plan_price_id, price_plan
from .schemas import UserState

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/payments/paddle", tags=["payments"])

PENDING_PRICE_KEY = "gemzy_pending_price_id"
PENDING_REQUESTED_KEY = "gemzy_pending_requested_at"
_TIER_RANK = {"Starter": 1, "Pro": 2, "Designer": 3}
_CYCLE_RANK = {"monthly": 1, "yearly": 2}


# ---------------------------------------------------------------------------
# Configuration and HTTP client
# ---------------------------------------------------------------------------


def _api_key() -> str:
    return (os.getenv("PADDLE_API_KEY") or "").strip()


def paddle_environment() -> str:
    explicit = (os.getenv("PADDLE_ENVIRONMENT") or "").strip().lower()
    if explicit in {"sandbox", "live"}:
        return explicit
    return "sandbox" if _api_key().startswith("pdl_sdbx_") else "live"


def is_configured() -> bool:
    return bool(_api_key())


def _base_url() -> str:
    return "https://sandbox-api.paddle.com" if paddle_environment() == "sandbox" else "https://api.paddle.com"


class PaddleError(Exception):
    def __init__(self, status_code: int, code: str, detail: str):
        super().__init__(f"Paddle {status_code} {code}: {detail}")
        self.status_code = status_code
        self.code = code
        self.detail = detail


def _request(method: str, path: str, *, json: dict | None = None, params: dict | None = None) -> Any:
    if not is_configured():
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Paddle billing is not configured")
    headers = {"Authorization": f"Bearer {_api_key()}", "Content-Type": "application/json"}
    try:
        with httpx.Client(timeout=20) as client:
            resp = client.request(method, f"{_base_url()}{path}", headers=headers, json=json, params=params)
    except httpx.RequestError as exc:
        logger.exception("[Paddle] request failed: %s %s", method, path)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Failed to reach Paddle") from exc
    body = resp.json() if resp.content else {}
    if resp.status_code >= 400:
        error = body.get("error") or {}
        raise PaddleError(resp.status_code, str(error.get("code") or "unknown"), str(error.get("detail") or resp.text[:300]))
    return body


# ---------------------------------------------------------------------------
# Finding the signed-in user's Paddle subscription
# ---------------------------------------------------------------------------


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _find_subscription(user_id: str) -> dict:
    """The user's active Paddle subscription, located through RevenueCat."""
    from .payments import _fetch_rc_subscriber_sync  # local import: payments imports this module

    subscriber = _fetch_rc_subscriber_sync(user_id)
    now = datetime.now(timezone.utc)
    candidates: list[tuple[datetime, str]] = []
    for sub in (subscriber.get("subscriptions") or {}).values():
        if not isinstance(sub, dict) or str(sub.get("store", "")).lower() != "paddle":
            continue
        expires = _parse_dt(sub.get("expires_date"))
        if expires is not None and expires <= now:
            continue
        txn = sub.get("store_transaction_id")
        if txn:
            candidates.append((expires or datetime.max.replace(tzinfo=timezone.utc), str(txn)))
    if not candidates:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No active web subscription")

    transaction = _request("GET", f"/transactions/{max(candidates)[1]}")["data"]
    subscription_id = transaction.get("subscription_id")
    if not subscription_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No active web subscription")
    subscription = _request("GET", f"/subscriptions/{subscription_id}")["data"]

    # Ownership guard: RevenueCat stamps the app user id on every Paddle purchase.
    owner = (subscription.get("custom_data") or {}).get("rc_user_id")
    if owner and owner != user_id:
        logger.warning("[Paddle] subscription %s belongs to %s, not %s", subscription_id, owner, user_id)
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Subscription belongs to another account")
    return subscription


def _current_price_id(subscription: dict) -> str | None:
    items = subscription.get("items") or []
    return ((items[0] or {}).get("price") or {}).get("id") if items else None


def _pending(subscription: dict) -> str | None:
    return (subscription.get("custom_data") or {}).get(PENDING_PRICE_KEY)


def _custom_data_with(subscription: dict, pending_price_id: str | None) -> dict:
    """Merge our keys into custom_data; RevenueCat's own keys must be kept."""
    data = {k: v for k, v in (subscription.get("custom_data") or {}).items() if k not in {PENDING_PRICE_KEY, PENDING_REQUESTED_KEY}}
    if pending_price_id:
        data[PENDING_PRICE_KEY] = pending_price_id
        data[PENDING_REQUESTED_KEY] = datetime.now(timezone.utc).isoformat()
    return data


def _summary(subscription: dict) -> dict:
    price_id = _current_price_id(subscription)
    plan = price_plan(price_id)
    pending_id = _pending(subscription)
    pending = price_plan(pending_id) if pending_id else None
    scheduled = subscription.get("scheduled_change") or None
    unit = (((subscription.get("items") or [{}])[0] or {}).get("price") or {}).get("unit_price") or {}
    return {
        "subscriptionId": subscription.get("id"),
        "status": subscription.get("status"),
        "plan": plan[0] if plan else None,
        "cycle": plan[1] if plan else None,
        "amount": unit.get("amount"),
        "currency": subscription.get("currency_code") or unit.get("currency_code"),
        "nextBilledAt": subscription.get("next_billed_at"),
        "scheduledChange": (
            {"action": scheduled.get("action"), "effectiveAt": scheduled.get("effective_at")} if scheduled else None
        ),
        "pendingChange": (
            {"plan": pending[0], "cycle": pending[1], "effectiveAt": subscription.get("next_billed_at")}
            if pending
            else None
        ),
    }


# ---------------------------------------------------------------------------
# Plan change rules
# ---------------------------------------------------------------------------


def change_timing(current: tuple[str, str], target: tuple[str, str]) -> Literal["now", "renewal"]:
    """Upgrades apply now; downgrades wait for renewal (same rule as the app stores)."""
    tier_delta = _TIER_RANK[target[0]] - _TIER_RANK[current[0]]
    if tier_delta > 0:
        return "now"
    if tier_delta < 0:
        return "renewal"
    return "now" if _CYCLE_RANK[target[1]] > _CYCLE_RANK[current[1]] else "renewal"


class PlanChangeRequest(BaseModel):
    plan: Literal["Starter", "Pro", "Designer"]
    cycle: Literal["monthly", "yearly"]


def _resolve_change(subscription: dict, body: PlanChangeRequest) -> tuple[str, Literal["now", "renewal"]]:
    if subscription.get("status") != "active":
        raise HTTPException(status.HTTP_409_CONFLICT, "Your subscription isn't active")
    if subscription.get("scheduled_change"):
        raise HTTPException(status.HTTP_409_CONFLICT, "Resume your plan before changing it")
    current = price_plan(_current_price_id(subscription))
    if not current:
        raise HTTPException(status.HTTP_409_CONFLICT, "Your current plan can't be changed here")
    target_price = plan_price_id(paddle_environment(), body.plan, body.cycle)
    if not target_price:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "That plan isn't available")
    if (body.plan, body.cycle) == current:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "You're already on this plan")
    return target_price, change_timing(current, (body.plan, body.cycle))


def _immediate_update_body(price_id: str) -> dict:
    return {
        "items": [{"price_id": price_id, "quantity": 1}],
        "proration_billing_mode": "prorated_immediately",
        "on_payment_failure": "prevent_change",
    }


def _paddle_http_error(exc: PaddleError) -> HTTPException:
    logger.warning("[Paddle] %s", exc)
    if "payment" in exc.code or exc.code.startswith("subscription_update_transaction"):
        return HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "Payment failed. Update your payment method and try again.")
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "Billing provider error. Please try again.")


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


def _run(fn, *args):
    try:
        return fn(*args)
    except PaddleError as exc:
        raise _paddle_http_error(exc) from exc


@router.get("/subscription")
async def get_subscription(current: UserState = Depends(get_current_user)) -> dict:
    return _summary(await asyncio.to_thread(_run, _find_subscription, current.id))


@router.post("/portal")
async def create_portal(current: UserState = Depends(get_current_user)) -> dict:
    def work() -> dict:
        sub = _find_subscription(current.id)
        session = _request(
            "POST",
            f"/customers/{sub['customer_id']}/portal-sessions",
            json={"subscription_ids": [sub["id"]]},
        )["data"]
        return {"url": session["urls"]["general"]["overview"]}

    return await asyncio.to_thread(_run, work)


@router.post("/change-plan/preview")
async def preview_plan_change(body: PlanChangeRequest, current: UserState = Depends(get_current_user)) -> dict:
    def work() -> dict:
        sub = _find_subscription(current.id)
        price_id, timing = _resolve_change(sub, body)
        if timing == "renewal":
            price = _request("GET", f"/prices/{price_id}")["data"]
            return {
                "timing": "renewal",
                "chargeNow": "0",
                "currency": price["unit_price"]["currency_code"],
                "nextAmount": price["unit_price"]["amount"],
                "effectiveAt": sub.get("next_billed_at"),
            }
        preview = _request("PATCH", f"/subscriptions/{sub['id']}/preview", json=_immediate_update_body(price_id))["data"]
        immediate = ((preview.get("immediate_transaction") or {}).get("details") or {}).get("totals") or {}
        nxt = ((preview.get("next_transaction") or {}).get("details") or {}).get("totals") or {}
        return {
            "timing": "now",
            "chargeNow": immediate.get("grand_total", "0"),
            "currency": immediate.get("currency_code") or nxt.get("currency_code") or sub.get("currency_code"),
            "nextAmount": nxt.get("grand_total"),
            "effectiveAt": preview.get("next_billed_at"),
        }

    return await asyncio.to_thread(_run, work)


@router.post("/change-plan")
async def change_plan(body: PlanChangeRequest, current: UserState = Depends(get_current_user)) -> dict:
    def work() -> dict:
        sub = _find_subscription(current.id)
        price_id, timing = _resolve_change(sub, body)
        if timing == "renewal":
            payload = {"custom_data": _custom_data_with(sub, price_id)}
        else:
            payload = {**_immediate_update_body(price_id), "custom_data": _custom_data_with(sub, None)}
        updated = _request("PATCH", f"/subscriptions/{sub['id']}", json=payload)["data"]
        logger.info("[Paddle] user=%s sub=%s -> %s (%s)", current.id, sub["id"], price_id, timing)
        return {"timing": timing, "subscription": _summary(updated)}

    return await asyncio.to_thread(_run, work)


@router.delete("/change-plan")
async def undo_plan_change(current: UserState = Depends(get_current_user)) -> dict:
    def work() -> dict:
        sub = _find_subscription(current.id)
        if not _pending(sub):
            return {"subscription": _summary(sub)}
        updated = _request("PATCH", f"/subscriptions/{sub['id']}", json={"custom_data": _custom_data_with(sub, None)})["data"]
        return {"subscription": _summary(updated)}

    return await asyncio.to_thread(_run, work)


@router.post("/cancel")
async def cancel_subscription(current: UserState = Depends(get_current_user)) -> dict:
    def work() -> dict:
        sub = _find_subscription(current.id)
        if _pending(sub):
            sub = _request("PATCH", f"/subscriptions/{sub['id']}", json={"custom_data": _custom_data_with(sub, None)})["data"]
        if not sub.get("scheduled_change"):
            sub = _request("POST", f"/subscriptions/{sub['id']}/cancel", json={"effective_from": "next_billing_period"})["data"]
        logger.info("[Paddle] user=%s scheduled cancel of %s", current.id, sub["id"])
        return {"subscription": _summary(sub)}

    return await asyncio.to_thread(_run, work)


@router.post("/resume")
async def resume_subscription(current: UserState = Depends(get_current_user)) -> dict:
    def work() -> dict:
        sub = _find_subscription(current.id)
        if (sub.get("scheduled_change") or {}).get("action") == "cancel":
            sub = _request("PATCH", f"/subscriptions/{sub['id']}", json={"scheduled_change": None})["data"]
        return {"subscription": _summary(sub)}

    return await asyncio.to_thread(_run, work)


# ---------------------------------------------------------------------------
# Worker: apply scheduled downgrades shortly before renewal
# ---------------------------------------------------------------------------


def _lead_time() -> timedelta:
    return timedelta(seconds=float(os.getenv("PADDLE_PENDING_CHANGE_LEAD_SECONDS", str(3 * 3600))))


def process_due_plan_changes() -> int:
    """Apply pending downgrades whose renewal is within the lead time. Idempotent."""
    if not is_configured():
        return 0
    deadline = datetime.now(timezone.utc) + _lead_time()
    applied = 0
    after: str | None = None
    while True:
        params: dict[str, Any] = {"status": "active", "per_page": 200}
        if after:
            params["after"] = after
        page = _request("GET", "/subscriptions", params=params)
        subs = page.get("data") or []
        for sub in subs:
            pending = _pending(sub)
            next_billed = _parse_dt(sub.get("next_billed_at"))
            if not pending or not next_billed or next_billed > deadline or sub.get("scheduled_change"):
                continue
            body: dict[str, Any] = {"custom_data": _custom_data_with(sub, None)}
            if _current_price_id(sub) != pending:
                body.update(items=[{"price_id": pending, "quantity": 1}], proration_billing_mode="do_not_bill")
            try:
                _request("PATCH", f"/subscriptions/{sub['id']}", json=body)
                applied += 1
                logger.info("[Paddle] applied scheduled change %s -> %s", sub["id"], pending)
            except PaddleError:
                logger.exception("[Paddle] failed to apply scheduled change for %s", sub["id"])
        if not (page.get("meta") or {}).get("pagination", {}).get("has_more") or not subs:
            return applied
        after = subs[-1]["id"]


__all__ = ["router", "process_due_plan_changes", "change_timing", "is_configured"]
