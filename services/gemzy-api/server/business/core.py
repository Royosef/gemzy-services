"""Gemzy Business core: org context, roles/permissions, audit and credit ledger.

Authorization model (v1): fixed roles mapped to atomic permission keys in code.
Call sites only ever ask ``authorize(ctx, "<permission>")`` so a configurable
role builder can replace ROLE_PERMISSIONS later without touching them.

All data access uses the service-role client and is scoped by org explicitly;
never trust an org/brand id from the client without resolving membership.
"""

from __future__ import annotations

import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import Depends, HTTPException, Request, status

from ..auth import get_current_user
from ..schemas import UserState
from ..supabase_client import get_client

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Plumbing
# ---------------------------------------------------------------------------


_DB_OVERRIDE: Any = None


def db():
    """Service-role client. Single seam so tests can swap in a fake
    (set ``core._DB_OVERRIDE``)."""

    return _DB_OVERRIDE if _DB_OVERRIDE is not None else get_client()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id() -> str:
    return str(uuid.uuid4())


def is_uuid(value: Any) -> bool:
    try:
        uuid.UUID(str(value))
        return True
    except (ValueError, TypeError, AttributeError):
        return False


def business_api_enabled() -> bool:
    return os.getenv("BUSINESS_API_ENABLED", "").strip().lower() in {"1", "true", "yes", "on"}


def require_business_api() -> None:
    """Router-level guard: the whole /business surface 404s when disabled."""

    if not business_api_enabled():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")


def not_found(what: str = "Not found") -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=what)


def forbidden(detail: str = "You don't have permission to do this.") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def conflict(detail: str, code: str | None = None) -> HTTPException:
    body: Any = {"message": detail, "code": code} if code else detail
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=body)


def bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=detail)


def first(rows: Any) -> dict | None:
    if isinstance(rows, list):
        return rows[0] if rows else None
    return rows if isinstance(rows, dict) else None


# ---------------------------------------------------------------------------
# Roles and permissions
# ---------------------------------------------------------------------------

ROLES = ("owner", "admin", "member", "reviewer")
ROLE_RANK = {"reviewer": 1, "member": 2, "admin": 3, "owner": 4}
INVITABLE_ROLES = ("admin", "member", "reviewer")

PERMISSIONS: dict[str, str] = {
    "org.read": "See the organization",
    "org.settings.manage": "Rename the organization and change settings",
    "org.ownership.transfer": "Transfer ownership",
    "brands.read": "See brands",
    "brands.manage": "Create, rename and archive brands",
    "members.read": "See members",
    "members.invite": "Invite people",
    "members.remove": "Remove members",
    "roles.assign": "Change member roles",
    "catalog.read": "See products and variants",
    "catalog.import": "Import catalog files and images",
    "catalog.update": "Edit and archive products",
    "collections.read": "See collections",
    "collections.manage": "Create and edit collections",
    "presets.read": "See brand presets",
    "presets.manage": "Create, edit, publish and archive brand presets",
    "batches.read": "See batch runs",
    "batches.run": "Quote and launch batch runs",
    "batches.control": "Pause, resume and cancel runs",
    "batches.regenerate": "Regenerate outputs",
    "assets.read": "See generated images",
    "assets.download": "Download images and exports",
    "qc.read": "See quality check results",
    "reviews.approve": "Approve and reject outputs",
    "usage.read": "See credit balance and usage",
    "audit.read": "See the audit log",
}

_READ = {
    "org.read",
    "brands.read",
    "catalog.read",
    "collections.read",
    "presets.read",
    "batches.read",
    "assets.read",
    "assets.download",
    "qc.read",
}

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    "owner": frozenset(PERMISSIONS),
    "admin": frozenset(set(PERMISSIONS) - {"org.ownership.transfer"}),
    "member": frozenset(
        _READ
        | {
            "members.read",
            "catalog.import",
            "catalog.update",
            "collections.manage",
            "presets.manage",
            "batches.run",
            "batches.control",
            "batches.regenerate",
            "reviews.approve",
            "usage.read",
        }
    ),
    "reviewer": frozenset(_READ | {"members.read", "reviews.approve"}),
}


@dataclass
class OrgContext:
    user: UserState
    org: dict[str, Any]
    membership: dict[str, Any]
    permissions: frozenset[str] = field(default_factory=frozenset)

    @property
    def org_id(self) -> str:
        return str(self.org["id"])

    @property
    def role(self) -> str:
        return str(self.membership["role"])

    @property
    def is_business(self) -> bool:
        return self.org.get("kind") == "business" and bool(self.org.get("business_enabled"))

    def can(self, permission: str) -> bool:
        return permission in self.permissions


def permissions_for(role: str) -> frozenset[str]:
    return ROLE_PERMISSIONS.get(role, frozenset())


def authorize(ctx: OrgContext, permission: str, *, business_only: bool = True) -> None:
    """Raise 403 unless the member holds ``permission`` (and org is business)."""

    if permission not in PERMISSIONS:  # programming error, fail closed
        raise forbidden()
    if business_only and not ctx.is_business:
        raise forbidden("Gemzy Business isn't enabled for this organization.")
    if not ctx.can(permission):
        raise forbidden()


def can_manage_role(actor_role: str, target_role: str) -> bool:
    """Actors may only grant or change roles strictly below their own rank
    (owners: admin and below; admins: member and reviewer). Ownership only
    moves through an explicit transfer."""

    if target_role == "owner":
        return False
    return ROLE_RANK.get(actor_role, 0) > ROLE_RANK.get(target_role, 0)


# ---------------------------------------------------------------------------
# Organization resolution
# ---------------------------------------------------------------------------


def ensure_personal_org(user_id: str) -> str | None:
    """Idempotently create the user's personal org (DB function)."""

    try:
        resp = db().rpc("ensure_personal_org", {"p_user_id": user_id}).execute()
    except Exception:
        logger.exception("ensure_personal_org failed for %s", user_id)
        return None
    data = resp.data
    if isinstance(data, list):
        data = data[0] if data else None
    if isinstance(data, dict):
        data = next(iter(data.values()), None)
    return str(data) if data else None


def load_org_context(org_id: str, user: UserState) -> OrgContext:
    if not is_uuid(org_id):
        raise not_found("Organization not found")
    membership = first(
        db()
        .table("memberships")
        .select("*")
        .eq("org_id", org_id)
        .eq("user_id", user.id)
        .eq("status", "active")
        .limit(1)
        .execute()
        .data
    )
    if membership is None:
        # Same answer for "doesn't exist" and "not yours": no org enumeration.
        raise not_found("Organization not found")
    org = first(db().table("organizations").select("*").eq("id", org_id).limit(1).execute().data)
    if org is None or org.get("status") != "active":
        raise not_found("Organization not found")
    return OrgContext(
        user=user,
        org=org,
        membership=membership,
        permissions=permissions_for(str(membership.get("role"))),
    )


def get_org_context(org_id: str, user: UserState = Depends(get_current_user)) -> OrgContext:
    """FastAPI dependency for routes under /business/v1/orgs/{org_id}/..."""

    return load_org_context(org_id, user)


def load_brand(ctx: OrgContext, brand_id: str | None) -> dict[str, Any]:
    """Resolve a brand inside the caller's org (never cross-org)."""

    if brand_id is None:
        rows = (
            db()
            .table("brands")
            .select("*")
            .eq("org_id", ctx.org_id)
            .is_("archived_at", "null")
            .order("created_at")
            .limit(1)
            .execute()
            .data
        )
        brand = first(rows)
        if brand is None:
            raise not_found("Brand not found")
        return brand
    if not is_uuid(brand_id):
        raise not_found("Brand not found")
    brand = first(
        db().table("brands").select("*").eq("id", brand_id).eq("org_id", ctx.org_id).limit(1).execute().data
    )
    if brand is None:
        raise not_found("Brand not found")
    return brand


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------


def record_audit(
    org_id: str,
    *,
    action: str,
    resource_type: str,
    resource_id: str | None = None,
    actor_user_id: str | None = None,
    actor_type: str = "user",
    brand_id: str | None = None,
    change: dict[str, Any] | None = None,
    request: Request | None = None,
) -> None:
    """Append an audit event. Never raises: auditing must not break actions,
    but failures are logged loudly."""

    row = {
        "id": new_id(),
        "org_id": org_id,
        "brand_id": brand_id,
        "actor_user_id": actor_user_id,
        "actor_type": actor_type,
        "action": action,
        "resource_type": resource_type,
        "resource_id": resource_id,
        "request_id": (request.headers.get("x-request-id") if request is not None else None),
        "change_json": change or {},
        "created_at": now_iso(),
    }
    try:
        db().table("audit_events").insert(row).execute()
    except Exception:
        logger.exception("Failed to record audit event %s for org %s", action, org_id)


def audit(ctx: OrgContext, action: str, resource_type: str, resource_id: str | None = None, **kwargs: Any) -> None:
    record_audit(
        ctx.org_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        actor_user_id=ctx.user.id,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Org credit ledger (business orgs). Personal orgs use profiles credits.
# ---------------------------------------------------------------------------


class InsufficientOrgCredits(Exception):
    pass


def ledger_apply(
    org_id: str,
    *,
    op_key: str,
    kind: str,
    amount: int,
    units: int = 0,
    category: str | None = None,
    run_id: str | None = None,
    actor_user_id: str | None = None,
    note: str | None = None,
) -> tuple[bool, int]:
    """Apply one idempotent ledger operation. Returns (applied, balance)."""

    try:
        resp = (
            db()
            .rpc(
                "org_ledger_apply",
                {
                    "p_org_id": org_id,
                    "p_op_key": op_key,
                    "p_kind": kind,
                    "p_amount": int(amount),
                    "p_units": int(units),
                    "p_category": category,
                    "p_run_id": run_id,
                    "p_actor_user_id": actor_user_id,
                    "p_note": note,
                },
            )
            .execute()
        )
    except Exception as exc:
        if "insufficient_org_credits" in str(exc):
            raise InsufficientOrgCredits() from exc
        raise
    row = first(resp.data) or {}
    return bool(row.get("applied")), int(row.get("balance") or 0)


def org_balance(org_id: str) -> int:
    resp = db().rpc("org_credit_balance", {"p_org_id": org_id}).execute()
    data = resp.data
    if isinstance(data, list):
        data = data[0] if data else 0
    if isinstance(data, dict):
        data = next(iter(data.values()), 0)
    return int(data or 0)


def charge_org(
    ctx: OrgContext,
    *,
    op_key: str,
    amount: int,
    category: str,
    run_id: str | None = None,
    note: str | None = None,
) -> int:
    """The single seam for spending business credits (reserve). Raises 409
    with code insufficient_credits when the balance can't cover it."""

    try:
        _, balance = ledger_apply(
            ctx.org_id,
            op_key=op_key,
            kind="reserve",
            amount=-abs(int(amount)),
            units=abs(int(amount)),
            category=category,
            run_id=run_id,
            actor_user_id=ctx.user.id,
            note=note,
        )
    except InsufficientOrgCredits as exc:
        raise conflict("Not enough organization credits for this run.", "insufficient_credits") from exc
    return balance
