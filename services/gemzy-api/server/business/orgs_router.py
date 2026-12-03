"""/business/v1: organizations, brands, members, invitations, usage, audit."""

from __future__ import annotations

import hashlib
import html
import logging
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, status
from pydantic import BaseModel, Field

from ..auth import get_current_user
from ..schemas import UserState
from .core import (
    INVITABLE_ROLES,
    PERMISSIONS,
    ROLE_RANK,
    OrgContext,
    audit,
    authorize,
    bad_request,
    can_manage_role,
    conflict,
    db,
    ensure_personal_org,
    first,
    forbidden,
    get_org_context,
    is_uuid,
    ledger_apply,
    load_brand,
    new_id,
    not_found,
    now_iso,
    org_balance,
    permissions_for,
    record_audit,
    require_business_api,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/business/v1",
    tags=["business"],
    dependencies=[Depends(require_business_api)],
)

INVITATION_TTL = timedelta(days=7)

# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class OrgSummary(BaseModel):
    id: str
    kind: Literal["personal", "business"]
    name: str
    businessEnabled: bool
    role: str
    permissions: list[str]
    maxSlotsPerRun: int
    maxConcurrentJobs: int


class OrgListResponse(BaseModel):
    orgs: list[OrgSummary]


class UpdateOrgPayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class Brand(BaseModel):
    id: str
    name: str
    archived: bool
    createdAt: str | None = None


class BrandListResponse(BaseModel):
    brands: list[Brand]


class BrandPayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class UpdateBrandPayload(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    archived: bool | None = None


class Member(BaseModel):
    id: str
    userId: str
    name: str | None = None
    avatarUrl: str | None = None
    role: str
    status: str
    joinedAt: str | None = None
    isYou: bool = False


class MemberListResponse(BaseModel):
    members: list[Member]


class UpdateMemberPayload(BaseModel):
    role: Literal["admin", "member", "reviewer"]


class TransferOwnershipPayload(BaseModel):
    membershipId: str


class InvitePayload(BaseModel):
    email: str = Field(min_length=3, max_length=320)
    role: Literal["admin", "member", "reviewer"] = "member"


class Invitation(BaseModel):
    id: str
    email: str
    role: str
    status: str
    expiresAt: str
    createdAt: str | None = None


class CreatedInvitation(Invitation):
    acceptUrl: str
    emailSent: bool


class InvitationListResponse(BaseModel):
    invitations: list[Invitation]


class AcceptInvitationPayload(BaseModel):
    token: str = Field(min_length=16, max_length=200)


class UsageEntry(BaseModel):
    id: str
    kind: str
    amount: int
    units: int
    category: str | None = None
    runId: str | None = None
    note: str | None = None
    createdAt: str


class UsageResponse(BaseModel):
    balance: int
    consumed: int
    reserved: int
    granted: int
    entries: list[UsageEntry]


class AuditEvent(BaseModel):
    id: str
    action: str
    resourceType: str
    resourceId: str | None = None
    actorUserId: str | None = None
    actorType: str
    change: dict[str, Any] = Field(default_factory=dict)
    createdAt: str


class AuditResponse(BaseModel):
    events: list[AuditEvent]
    # Matching events in total (for "load more"); None when not counted.
    total: int | None = None


# Activity areas -> action prefixes (the "what" filter).
AUDIT_AREAS: dict[str, tuple[str, ...]] = {
    "runs": ("batch.", "review.", "assets."),
    "catalog": ("catalog.", "collection."),
    "presets": ("preset.",),
    "team": ("member.",),
    "credits": ("billing.",),
    "organization": ("org.", "brand."),
}


class PermissionCatalogResponse(BaseModel):
    permissions: dict[str, str]
    roles: dict[str, list[str]]


class AdminCreateOrgPayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    ownerUserId: str
    brandName: str | None = Field(default=None, max_length=120)


class AdminGrantPayload(BaseModel):
    amount: int = Field(ge=-1_000_000, le=1_000_000)
    note: str = Field(min_length=1, max_length=500)
    idempotencyKey: str = Field(min_length=8, max_length=120)


class AdminOrg(BaseModel):
    id: str
    name: str
    kind: str
    businessEnabled: bool
    ownerUserId: str | None = None
    balance: int


class AdminOrgListResponse(BaseModel):
    orgs: list[AdminOrg]


class AdminUpdateOrgPayload(BaseModel):
    businessEnabled: bool | None = None
    maxSlotsPerRun: int | None = Field(default=None, ge=1, le=10_000)
    maxConcurrentJobs: int | None = Field(default=None, ge=1, le=64)
    status: Literal["active", "suspended"] | None = None


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _org_summary(org: dict[str, Any], membership: dict[str, Any]) -> OrgSummary:
    role = str(membership.get("role"))
    return OrgSummary(
        id=str(org["id"]),
        kind=org.get("kind") or "personal",
        name=org.get("name") or "",
        businessEnabled=bool(org.get("business_enabled")),
        role=role,
        permissions=sorted(permissions_for(role)),
        maxSlotsPerRun=int(org.get("max_slots_per_run") or 1000),
        maxConcurrentJobs=int(org.get("max_concurrent_jobs") or 4),
    )


def _brand(row: dict[str, Any]) -> Brand:
    return Brand(
        id=str(row["id"]),
        name=row.get("name") or "",
        archived=bool(row.get("archived_at")),
        createdAt=row.get("created_at"),
    )


def _normalize_email(value: str) -> str:
    email = value.strip().lower()
    if "@" not in email or email.startswith("@") or email.endswith("@") or " " in email:
        raise bad_request("Enter a valid email address.")
    return email


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _web_app_url() -> str:
    explicit = os.getenv("BUSINESS_WEB_APP_URL", "").strip()
    if explicit:
        return explicit.rstrip("/")
    origins = [o.strip() for o in os.getenv("WEB_SESSION_ORIGINS", "").split(",") if o.strip()]
    return (origins[0] if origins else "http://localhost:5173").rstrip("/")


def _invitation(row: dict[str, Any]) -> Invitation:
    return Invitation(
        id=str(row["id"]),
        email=row.get("email_normalized") or "",
        role=row.get("role") or "member",
        status=_effective_invitation_status(row),
        expiresAt=row.get("expires_at") or "",
        createdAt=row.get("created_at"),
    )


def _effective_invitation_status(row: dict[str, Any]) -> str:
    if row.get("status") == "pending" and _parse_ts(row.get("expires_at")) <= datetime.now(timezone.utc):
        return "expired"
    return str(row.get("status"))


def _parse_ts(value: Any) -> datetime:
    if not value:
        return datetime.fromtimestamp(0, timezone.utc)
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _send_invitation_email(email: str, org_name: str, inviter: str | None, accept_url: str) -> bool:
    try:
        from ..dashboard_email_runtime import send_email
    except Exception:  # pragma: no cover - optional dependency path
        return False
    safe_org = html.escape(org_name)
    safe_inviter = html.escape(inviter or "A teammate")
    safe_url = html.escape(accept_url, quote=True)
    try:
        result = send_email(
            to=email,
            subject=f"You're invited to {org_name} on Gemzy",
            html=(
                f"<p>{safe_inviter} invited you to join <strong>{safe_org}</strong> on Gemzy.</p>"
                f'<p><a href="{safe_url}">Accept the invitation</a></p>'
                "<p>The link expires in 7 days. Sign in with this email address to accept.</p>"
            ),
            text=(
                f"{inviter or 'A teammate'} invited you to join {org_name} on Gemzy.\n"
                f"Accept: {accept_url}\nThe link expires in 7 days."
            ),
        )
    except Exception:
        logger.exception("Failed to send invitation email")
        return False
    return bool(result.get("success")) if isinstance(result, dict) else False


def _load_membership(ctx: OrgContext, membership_id: str) -> dict[str, Any]:
    if not is_uuid(membership_id):
        raise not_found("Member not found")
    row = first(
        db()
        .table("memberships")
        .select("*")
        .eq("id", membership_id)
        .eq("org_id", ctx.org_id)
        .limit(1)
        .execute()
        .data
    )
    if row is None:
        raise not_found("Member not found")
    return row


def _active_owner_count(org_id: str) -> int:
    rows = (
        db()
        .table("memberships")
        .select("id")
        .eq("org_id", org_id)
        .eq("role", "owner")
        .eq("status", "active")
        .execute()
        .data
    )
    return len(rows or [])


def _require_platform_admin(user: UserState) -> None:
    if not user.isAdmin:
        raise forbidden()


# ---------------------------------------------------------------------------
# Organizations
# ---------------------------------------------------------------------------


@router.get("/permissions", response_model=PermissionCatalogResponse)
def get_permission_catalog(_: UserState = Depends(get_current_user)) -> PermissionCatalogResponse:
    from .core import ROLE_PERMISSIONS

    return PermissionCatalogResponse(
        permissions=dict(PERMISSIONS),
        roles={role: sorted(perms) for role, perms in ROLE_PERMISSIONS.items()},
    )


@router.get("/me/orgs", response_model=OrgListResponse)
def list_my_orgs(user: UserState = Depends(get_current_user)) -> OrgListResponse:
    """The caller's organizations. Creates the personal org on first use."""

    memberships = (
        db().table("memberships").select("*").eq("user_id", user.id).eq("status", "active").execute().data
        or []
    )
    if not memberships:
        if ensure_personal_org(user.id):
            memberships = (
                db().table("memberships").select("*").eq("user_id", user.id).eq("status", "active").execute().data
                or []
            )
    by_org = {str(m["org_id"]): m for m in memberships}
    if not by_org:
        return OrgListResponse(orgs=[])
    orgs = db().table("organizations").select("*").in_("id", list(by_org)).eq("status", "active").execute().data or []
    summaries = [_org_summary(org, by_org[str(org["id"])]) for org in orgs]
    # Personal first, then business orgs alphabetically.
    summaries.sort(key=lambda o: (o.kind != "personal", o.name.lower()))
    return OrgListResponse(orgs=summaries)


@router.get("/orgs/{org_id}", response_model=OrgSummary)
def get_org(ctx: OrgContext = Depends(get_org_context)) -> OrgSummary:
    return _org_summary(ctx.org, ctx.membership)


@router.patch("/orgs/{org_id}", response_model=OrgSummary)
def update_org(
    payload: UpdateOrgPayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> OrgSummary:
    authorize(ctx, "org.settings.manage")
    name = payload.name.strip()
    if not name:
        raise bad_request("Name can't be empty.")
    db().table("organizations").update({"name": name, "updated_at": now_iso()}).eq("id", ctx.org_id).execute()
    audit(ctx, "org.renamed", "organization", ctx.org_id, change={"from": ctx.org.get("name"), "to": name}, request=request)
    ctx.org["name"] = name
    return _org_summary(ctx.org, ctx.membership)


# ---------------------------------------------------------------------------
# Brands
# ---------------------------------------------------------------------------


@router.get("/orgs/{org_id}/brands", response_model=BrandListResponse)
def list_brands(ctx: OrgContext = Depends(get_org_context)) -> BrandListResponse:
    authorize(ctx, "brands.read")
    rows = db().table("brands").select("*").eq("org_id", ctx.org_id).order("created_at").execute().data or []
    return BrandListResponse(brands=[_brand(row) for row in rows])


@router.post("/orgs/{org_id}/brands", response_model=Brand, status_code=status.HTTP_201_CREATED)
def create_brand(payload: BrandPayload, request: Request, ctx: OrgContext = Depends(get_org_context)) -> Brand:
    authorize(ctx, "brands.manage")
    row = {
        "id": new_id(),
        "org_id": ctx.org_id,
        "name": payload.name.strip(),
        "settings": {},
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    created = first(db().table("brands").insert(row).execute().data) or row
    audit(ctx, "brand.created", "brand", row["id"], brand_id=row["id"], change={"name": row["name"]}, request=request)
    return _brand(created)


@router.patch("/orgs/{org_id}/brands/{brand_id}", response_model=Brand)
def update_brand(
    brand_id: str, payload: UpdateBrandPayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> Brand:
    authorize(ctx, "brands.manage")
    brand = load_brand(ctx, brand_id)
    changes: dict[str, Any] = {}
    if payload.name is not None:
        changes["name"] = payload.name.strip()
    if payload.archived is not None:
        if payload.archived:
            active = (
                db().table("brands").select("id").eq("org_id", ctx.org_id).is_("archived_at", "null").execute().data
                or []
            )
            if not brand.get("archived_at") and len(active) <= 1:
                raise conflict("An organization needs at least one active brand.", "last_brand")
            changes["archived_at"] = brand.get("archived_at") or now_iso()
        else:
            changes["archived_at"] = None
    if not changes:
        return _brand(brand)
    changes["updated_at"] = now_iso()
    db().table("brands").update(changes).eq("id", brand["id"]).eq("org_id", ctx.org_id).execute()
    audit(ctx, "brand.updated", "brand", str(brand["id"]), brand_id=str(brand["id"]), change=changes, request=request)
    return _brand({**brand, **changes})


# ---------------------------------------------------------------------------
# Members
# ---------------------------------------------------------------------------


@router.get("/orgs/{org_id}/members", response_model=MemberListResponse)
def list_members(ctx: OrgContext = Depends(get_org_context)) -> MemberListResponse:
    authorize(ctx, "members.read", business_only=False)
    rows = db().table("memberships").select("*").eq("org_id", ctx.org_id).order("joined_at").execute().data or []
    user_ids = [str(r["user_id"]) for r in rows]
    profiles = (
        db().table("profiles").select("id,name,avatar_url").in_("id", user_ids).execute().data or []
        if user_ids
        else []
    )
    by_user = {str(p["id"]): p for p in profiles}
    members = [
        Member(
            id=str(r["id"]),
            userId=str(r["user_id"]),
            name=(by_user.get(str(r["user_id"])) or {}).get("name"),
            avatarUrl=(by_user.get(str(r["user_id"])) or {}).get("avatar_url"),
            role=str(r["role"]),
            status=str(r.get("status") or "active"),
            joinedAt=r.get("joined_at"),
            isYou=str(r["user_id"]) == ctx.user.id,
        )
        for r in rows
    ]
    members.sort(key=lambda m: (-ROLE_RANK.get(m.role, 0), (m.name or "").lower()))
    return MemberListResponse(members=members)


@router.patch("/orgs/{org_id}/members/{membership_id}", response_model=Member)
def update_member_role(
    membership_id: str,
    payload: UpdateMemberPayload,
    request: Request,
    ctx: OrgContext = Depends(get_org_context),
) -> Member:
    authorize(ctx, "roles.assign")
    target = _load_membership(ctx, membership_id)
    if str(target["user_id"]) == ctx.user.id:
        raise forbidden("You can't change your own role.")
    if not can_manage_role(ctx.role, str(target["role"])) or not can_manage_role(ctx.role, payload.role):
        raise forbidden("You can only manage roles below your own.")
    db().table("memberships").update({"role": payload.role, "updated_at": now_iso()}).eq("id", target["id"]).eq(
        "org_id", ctx.org_id
    ).execute()
    audit(
        ctx,
        "member.role_changed",
        "membership",
        str(target["id"]),
        change={"userId": str(target["user_id"]), "from": target["role"], "to": payload.role},
        request=request,
    )
    return Member(
        id=str(target["id"]),
        userId=str(target["user_id"]),
        role=payload.role,
        status=str(target.get("status") or "active"),
        joinedAt=target.get("joined_at"),
    )


@router.delete("/orgs/{org_id}/members/{membership_id}", status_code=status.HTTP_204_NO_CONTENT)
def remove_member(membership_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> None:
    target = _load_membership(ctx, membership_id)
    leaving_self = str(target["user_id"]) == ctx.user.id
    if ctx.org.get("kind") == "personal":
        raise forbidden("Personal workspaces can't change members.")
    if not leaving_self:
        authorize(ctx, "members.remove")
        if not can_manage_role(ctx.role, str(target["role"])):
            raise forbidden("You can only remove members below your own role.")
    if target["role"] == "owner" and _active_owner_count(ctx.org_id) <= 1:
        raise conflict("Transfer ownership before leaving.", "last_owner")
    db().table("memberships").delete().eq("id", target["id"]).eq("org_id", ctx.org_id).execute()
    audit(
        ctx,
        "member.left" if leaving_self else "member.removed",
        "membership",
        str(target["id"]),
        change={"userId": str(target["user_id"]), "role": target["role"]},
        request=request,
    )


@router.post("/orgs/{org_id}/ownership/transfer", response_model=MemberListResponse)
def transfer_ownership(
    payload: TransferOwnershipPayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> MemberListResponse:
    authorize(ctx, "org.ownership.transfer")
    target = _load_membership(ctx, payload.membershipId)
    if str(target["user_id"]) == ctx.user.id:
        raise bad_request("You already own this organization.")
    if target.get("status") != "active":
        raise conflict("That member isn't active.", "inactive_member")
    # New owner first, then demote: never a moment with zero owners.
    db().table("memberships").update({"role": "owner", "updated_at": now_iso()}).eq("id", target["id"]).eq(
        "org_id", ctx.org_id
    ).execute()
    db().table("organizations").update({"owner_user_id": str(target["user_id"]), "updated_at": now_iso()}).eq(
        "id", ctx.org_id
    ).execute()
    db().table("memberships").update({"role": "admin", "updated_at": now_iso()}).eq("id", ctx.membership["id"]).eq(
        "org_id", ctx.org_id
    ).execute()
    audit(
        ctx,
        "org.ownership_transferred",
        "organization",
        ctx.org_id,
        change={"from": ctx.user.id, "to": str(target["user_id"])},
        request=request,
    )
    ctx.membership["role"] = "admin"
    ctx.permissions = permissions_for("admin")
    return list_members(ctx)


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


@router.get("/orgs/{org_id}/invitations", response_model=InvitationListResponse)
def list_invitations(ctx: OrgContext = Depends(get_org_context)) -> InvitationListResponse:
    authorize(ctx, "members.invite")
    rows = (
        db().table("invitations").select("*").eq("org_id", ctx.org_id).eq("status", "pending").order(
            "created_at", desc=True
        ).execute().data
        or []
    )
    return InvitationListResponse(invitations=[_invitation(r) for r in rows])


@router.post(
    "/orgs/{org_id}/invitations", response_model=CreatedInvitation, status_code=status.HTTP_201_CREATED
)
def create_invitation(
    payload: InvitePayload, request: Request, ctx: OrgContext = Depends(get_org_context)
) -> CreatedInvitation:
    authorize(ctx, "members.invite")
    if payload.role not in INVITABLE_ROLES or not can_manage_role(ctx.role, payload.role):
        raise forbidden("You can only invite people to roles below your own.")
    email = _normalize_email(payload.email)
    if ctx.user.email and email == ctx.user.email.strip().lower():
        raise bad_request("You're already a member.")
    # Revoke an older pending invite to the same address (one live link each).
    db().table("invitations").update({"status": "revoked", "updated_at": now_iso()}).eq("org_id", ctx.org_id).eq(
        "email_normalized", email
    ).eq("status", "pending").execute()
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + INVITATION_TTL
    row = {
        "id": new_id(),
        "org_id": ctx.org_id,
        "email_normalized": email,
        "role": payload.role,
        "token_hash": _token_hash(token),
        "status": "pending",
        "invited_by": ctx.user.id,
        "expires_at": expires.isoformat(),
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("invitations").insert(row).execute()
    accept_url = f"{_web_app_url()}/business/invite?token={token}"
    sent = _send_invitation_email(email, str(ctx.org.get("name") or "Gemzy"), ctx.user.name, accept_url)
    audit(ctx, "member.invited", "invitation", row["id"], change={"email": email, "role": payload.role}, request=request)
    base = _invitation(row)
    return CreatedInvitation(**base.model_dump(), acceptUrl=accept_url, emailSent=sent)


@router.delete("/orgs/{org_id}/invitations/{invitation_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_invitation(invitation_id: str, request: Request, ctx: OrgContext = Depends(get_org_context)) -> None:
    authorize(ctx, "members.invite")
    if not is_uuid(invitation_id):
        raise not_found("Invitation not found")
    resp = (
        db()
        .table("invitations")
        .update({"status": "revoked", "updated_at": now_iso()}, count="exact")
        .eq("id", invitation_id)
        .eq("org_id", ctx.org_id)
        .eq("status", "pending")
        .execute()
    )
    if not (resp.count or 0):
        raise not_found("Invitation not found")
    audit(ctx, "member.invitation_revoked", "invitation", invitation_id, request=request)


@router.post("/invitations/accept", response_model=OrgSummary)
def accept_invitation(
    payload: AcceptInvitationPayload, request: Request, user: UserState = Depends(get_current_user)
) -> OrgSummary:
    row = first(
        db().table("invitations").select("*").eq("token_hash", _token_hash(payload.token)).limit(1).execute().data
    )
    if row is None or _effective_invitation_status(row) != "pending":
        raise not_found("This invitation is no longer valid.")
    if not user.email or user.email.strip().lower() != row["email_normalized"]:
        raise forbidden("This invitation was sent to a different email address.")
    org_id = str(row["org_id"])
    existing = first(
        db().table("memberships").select("*").eq("org_id", org_id).eq("user_id", user.id).limit(1).execute().data
    )
    # Claim the invitation first (single use even under concurrent accepts).
    claimed = (
        db()
        .table("invitations")
        .update({"status": "accepted", "accepted_by": user.id, "updated_at": now_iso()}, count="exact")
        .eq("id", row["id"])
        .eq("status", "pending")
        .execute()
    )
    if not (claimed.count or 0):
        raise not_found("This invitation is no longer valid.")
    if existing is None:
        membership = {
            "id": new_id(),
            "org_id": org_id,
            "user_id": user.id,
            "role": row["role"],
            "status": "active",
            "joined_at": now_iso(),
            "updated_at": now_iso(),
        }
        db().table("memberships").insert(membership).execute()
    else:
        membership = existing
    record_audit(
        org_id,
        action="member.joined",
        resource_type="membership",
        resource_id=str(membership["id"]),
        actor_user_id=user.id,
        change={"role": membership["role"], "invitationId": str(row["id"])},
        request=request,
    )
    org = first(db().table("organizations").select("*").eq("id", org_id).limit(1).execute().data)
    if org is None:
        raise not_found("Organization not found")
    return _org_summary(org, membership)


# ---------------------------------------------------------------------------
# Usage and audit
# ---------------------------------------------------------------------------


@router.get("/orgs/{org_id}/usage", response_model=UsageResponse)
def get_usage(ctx: OrgContext = Depends(get_org_context), limit: int = Query(50, ge=1, le=200)) -> UsageResponse:
    authorize(ctx, "usage.read")
    rows = (
        db().table("org_credit_ledger").select("*").eq("org_id", ctx.org_id).order("created_at", desc=True).execute().data
        or []
    )
    consumed = sum(int(r.get("units") or 0) for r in rows if r.get("kind") == "settle")
    granted = sum(int(r.get("amount") or 0) for r in rows if r.get("kind") in {"grant", "adjust"})
    reserved_total = sum(-int(r.get("amount") or 0) for r in rows if r.get("kind") == "reserve")
    released = sum(int(r.get("amount") or 0) for r in rows if r.get("kind") == "release")
    reserved = max(0, reserved_total - released - consumed)
    return UsageResponse(
        balance=org_balance(ctx.org_id),
        consumed=consumed,
        reserved=reserved,
        granted=granted,
        entries=[
            UsageEntry(
                id=str(r["id"]),
                kind=str(r["kind"]),
                amount=int(r.get("amount") or 0),
                units=int(r.get("units") or 0),
                category=r.get("category"),
                runId=str(r["run_id"]) if r.get("run_id") else None,
                note=r.get("note"),
                createdAt=str(r.get("created_at")),
            )
            for r in rows[:limit]
        ],
    )


def _parse_bound(value: str | None, *, end_of_day: bool) -> str | None:
    """'2026-12-01' or a full ISO time -> ISO timestamp (UTC when no zone)."""

    if not value:
        return None
    raw = value.strip()
    try:
        if len(raw) == 10:
            day = datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc)
            return (day + timedelta(days=1) if end_of_day else day).isoformat()
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise bad_request("Dates must look like 2026-12-01.") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


@router.get("/orgs/{org_id}/audit", response_model=AuditResponse)
def get_audit(
    ctx: OrgContext = Depends(get_org_context),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    actor: str | None = Query(None, description="A member's user id, 'gemzy' or 'system'."),
    area: str | None = Query(None, description="runs | catalog | presets | team | credits | organization"),
    since: str | None = Query(None, description="ISO date or time (inclusive)."),
    until: str | None = Query(None, description="ISO date or time (exclusive; a bare date means the end of that day)."),
) -> AuditResponse:
    authorize(ctx, "audit.read")
    query = db().table("audit_events").select("*", count="exact").eq("org_id", ctx.org_id)
    if actor:
        if actor == "gemzy":
            query = query.eq("actor_type", "admin")
        elif actor == "system":
            query = query.eq("actor_type", "system")
        elif is_uuid(actor):
            query = query.eq("actor_user_id", actor).eq("actor_type", "user")
        else:
            raise bad_request("Unknown actor.")
    if area:
        prefixes = AUDIT_AREAS.get(area)
        if prefixes is None:
            raise bad_request("Unknown activity area.")
        query = query.or_(",".join(f"action.like.{p}*" for p in prefixes))
    since_ts = _parse_bound(since, end_of_day=False)
    until_ts = _parse_bound(until, end_of_day=True)
    if since_ts:
        query = query.gte("created_at", since_ts)
    if until_ts:
        query = query.lt("created_at", until_ts)
    resp = query.order("created_at", desc=True).range(offset, offset + limit - 1).execute()
    rows = resp.data or []
    return AuditResponse(
        total=getattr(resp, "count", None),
        events=[
            AuditEvent(
                id=str(r["id"]),
                action=str(r["action"]),
                resourceType=str(r["resource_type"]),
                resourceId=r.get("resource_id"),
                actorUserId=str(r["actor_user_id"]) if r.get("actor_user_id") else None,
                actorType=str(r.get("actor_type") or "user"),
                change=r.get("change_json") or {},
                createdAt=str(r.get("created_at")),
            )
            for r in rows
        ]
    )


# ---------------------------------------------------------------------------
# Platform admin (Gemzy staff): create business orgs, grant pilot credits
# ---------------------------------------------------------------------------


def _admin_org(org: dict[str, Any]) -> AdminOrg:
    return AdminOrg(
        id=str(org["id"]),
        name=org.get("name") or "",
        kind=org.get("kind") or "business",
        businessEnabled=bool(org.get("business_enabled")),
        ownerUserId=str(org["owner_user_id"]) if org.get("owner_user_id") else None,
        balance=org_balance(str(org["id"])),
    )


@router.get("/admin/orgs", response_model=AdminOrgListResponse)
def admin_list_orgs(user: UserState = Depends(get_current_user)) -> AdminOrgListResponse:
    _require_platform_admin(user)
    rows = db().table("organizations").select("*").eq("kind", "business").order("created_at", desc=True).execute().data or []
    return AdminOrgListResponse(orgs=[_admin_org(r) for r in rows])


@router.post("/admin/orgs", response_model=AdminOrg, status_code=status.HTTP_201_CREATED)
def admin_create_org(
    payload: AdminCreateOrgPayload, request: Request, user: UserState = Depends(get_current_user)
) -> AdminOrg:
    _require_platform_admin(user)
    if not is_uuid(payload.ownerUserId):
        raise bad_request("ownerUserId must be a user id.")
    owner = first(db().table("profiles").select("id,name").eq("id", payload.ownerUserId).limit(1).execute().data)
    if owner is None:
        raise not_found("User not found")
    org_id = new_id()
    org = {
        "id": org_id,
        "kind": "business",
        "name": payload.name.strip(),
        "owner_user_id": payload.ownerUserId,
        "business_enabled": True,
        "status": "active",
        "max_slots_per_run": 1000,
        "max_concurrent_jobs": 4,
        "created_at": now_iso(),
        "updated_at": now_iso(),
    }
    db().table("organizations").insert(org).execute()
    db().table("brands").insert(
        {
            "id": new_id(),
            "org_id": org_id,
            "name": (payload.brandName or payload.name).strip(),
            "settings": {},
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
    ).execute()
    db().table("memberships").insert(
        {
            "id": new_id(),
            "org_id": org_id,
            "user_id": payload.ownerUserId,
            "role": "owner",
            "status": "active",
            "joined_at": now_iso(),
            "updated_at": now_iso(),
        }
    ).execute()
    record_audit(
        org_id,
        action="org.created",
        resource_type="organization",
        resource_id=org_id,
        actor_user_id=user.id,
        actor_type="admin",
        change={"name": org["name"], "ownerUserId": payload.ownerUserId},
        request=request,
    )
    return _admin_org(org)


@router.patch("/admin/orgs/{org_id}", response_model=AdminOrg)
def admin_update_org(
    org_id: str, payload: AdminUpdateOrgPayload, request: Request, user: UserState = Depends(get_current_user)
) -> AdminOrg:
    _require_platform_admin(user)
    if not is_uuid(org_id):
        raise not_found("Organization not found")
    org = first(db().table("organizations").select("*").eq("id", org_id).limit(1).execute().data)
    if org is None:
        raise not_found("Organization not found")
    changes: dict[str, Any] = {}
    if payload.businessEnabled is not None:
        changes["business_enabled"] = payload.businessEnabled
    if payload.maxSlotsPerRun is not None:
        changes["max_slots_per_run"] = payload.maxSlotsPerRun
    if payload.maxConcurrentJobs is not None:
        changes["max_concurrent_jobs"] = payload.maxConcurrentJobs
    if payload.status is not None:
        changes["status"] = payload.status
    if changes:
        changes["updated_at"] = now_iso()
        db().table("organizations").update(changes).eq("id", org_id).execute()
        record_audit(
            org_id,
            action="org.admin_updated",
            resource_type="organization",
            resource_id=org_id,
            actor_user_id=user.id,
            actor_type="admin",
            change=changes,
            request=request,
        )
    return _admin_org({**org, **changes})


@router.post("/admin/orgs/{org_id}/credits", response_model=AdminOrg)
def admin_grant_credits(
    org_id: str, payload: AdminGrantPayload, request: Request, user: UserState = Depends(get_current_user)
) -> AdminOrg:
    _require_platform_admin(user)
    if not is_uuid(org_id):
        raise not_found("Organization not found")
    org = first(db().table("organizations").select("*").eq("id", org_id).limit(1).execute().data)
    if org is None or org.get("kind") != "business":
        raise not_found("Organization not found")
    if payload.amount == 0:
        raise bad_request("Amount can't be zero.")
    from .core import InsufficientOrgCredits

    try:
        applied, _ = ledger_apply(
            org_id,
            op_key=f"admin:{org_id}:{payload.idempotencyKey}",
            kind="grant" if payload.amount > 0 else "adjust",
            amount=payload.amount,
            actor_user_id=user.id,
            note=payload.note,
            category="admin",
        )
    except InsufficientOrgCredits as exc:
        raise conflict("That would take the balance below zero.", "insufficient_credits") from exc
    if applied:
        record_audit(
            org_id,
            action="billing.credits_granted" if payload.amount > 0 else "billing.credits_adjusted",
            resource_type="organization",
            resource_id=org_id,
            actor_user_id=user.id,
            actor_type="admin",
            change={"amount": payload.amount, "note": payload.note},
            request=request,
        )
    return _admin_org(org)
