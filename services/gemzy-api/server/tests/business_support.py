"""Shared fixtures for Gemzy Business tests (fake DB, users, app client)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Iterable

from fastapi import FastAPI
from fastapi.testclient import TestClient

from server import auth
from server.business import core
from server.schemas import UserState
from server.tests.fake_db import FakeAPIError, FakeDB


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def make_db() -> FakeDB:
    fake = FakeDB()
    fake.add_unique("memberships", "org_id", "user_id")
    fake.add_unique("invitations", "token_hash")
    fake.add_unique("org_credit_ledger", "op_key")

    def ensure_personal_org(params: dict) -> Any:
        user_id = params["p_user_id"]
        existing = [o for o in fake.rows("organizations", owner_user_id=user_id, kind="personal")]
        if existing:
            return existing[0]["id"]
        profile = fake.rows("profiles", id=user_id)
        if not profile:
            return None
        org_id = str(uuid.uuid4())
        fake.table("organizations").insert(
            {
                "id": org_id,
                "kind": "personal",
                "name": profile[0].get("name") or "Personal",
                "owner_user_id": user_id,
                "business_enabled": False,
                "status": "active",
                "max_slots_per_run": 1000,
                "max_concurrent_jobs": 4,
                "created_at": now(),
            }
        ).execute()
        fake.table("brands").insert({"id": str(uuid.uuid4()), "org_id": org_id, "name": "Personal", "archived_at": None, "created_at": now()}).execute()
        fake.table("memberships").insert(
            {"id": str(uuid.uuid4()), "org_id": org_id, "user_id": user_id, "role": "owner", "status": "active", "joined_at": now()}
        ).execute()
        return org_id

    def balance(org_id: str) -> int:
        return sum(int(r["amount"]) for r in fake.rows("org_credit_ledger", org_id=org_id))

    def ledger_apply(params: dict) -> Any:
        org_id = params["p_org_id"]
        if not fake.rows("organizations", id=org_id):
            raise FakeAPIError("organization_not_found", "P0001")
        current = balance(org_id)
        if fake.rows("org_credit_ledger", op_key=params["p_op_key"]):
            return [{"applied": False, "balance": current}]
        amount = int(params["p_amount"])
        if amount < 0 and current + amount < 0:
            raise FakeAPIError("insufficient_org_credits", "P0001")
        fake.table("org_credit_ledger").insert(
            {
                "id": str(uuid.uuid4()),
                "org_id": org_id,
                "op_key": params["p_op_key"],
                "kind": params["p_kind"],
                "amount": amount,
                "units": max(0, int(params.get("p_units") or 0)),
                "category": params.get("p_category"),
                "run_id": params.get("p_run_id"),
                "actor_user_id": params.get("p_actor_user_id"),
                "note": params.get("p_note"),
                "created_at": now(),
            }
        ).execute()
        return [{"applied": True, "balance": current + amount}]

    fake.rpcs["ensure_personal_org"] = ensure_personal_org
    fake.rpcs["org_ledger_apply"] = ledger_apply
    fake.rpcs["org_credit_balance"] = lambda params: balance(params["p_org_id"])
    return fake


def add_user(fake: FakeDB, name: str, email: str | None = None, *, admin: bool = False) -> UserState:
    user_id = str(uuid.uuid4())
    fake.table("profiles").insert({"id": user_id, "name": name, "avatar_url": None}).execute()
    return UserState(id=user_id, name=name, email=email or f"{name.lower()}@example.com", credits=0, isAdmin=admin)


def add_business_org(
    fake: FakeDB,
    owner: UserState,
    *,
    name: str = "Acme Jewelry",
    members: Iterable[tuple[UserState, str]] = (),
    credits: int = 0,
    enabled: bool = True,
) -> dict[str, Any]:
    org_id = str(uuid.uuid4())
    org = {
        "id": org_id,
        "kind": "business",
        "name": name,
        "owner_user_id": owner.id,
        "business_enabled": enabled,
        "status": "active",
        "max_slots_per_run": 1000,
        "max_concurrent_jobs": 4,
        "created_at": now(),
    }
    fake.table("organizations").insert(org).execute()
    brand_id = str(uuid.uuid4())
    fake.table("brands").insert({"id": brand_id, "org_id": org_id, "name": name, "archived_at": None, "created_at": now()}).execute()
    for user, role in [(owner, "owner"), *members]:
        fake.table("memberships").insert(
            {"id": str(uuid.uuid4()), "org_id": org_id, "user_id": user.id, "role": role, "status": "active", "joined_at": now()}
        ).execute()
    if credits:
        fake.rpcs["org_ledger_apply"](
            {"p_org_id": org_id, "p_op_key": f"seed:{org_id}", "p_kind": "grant", "p_amount": credits}
        )
    org["brand_id"] = brand_id
    return org


class Session:
    """A TestClient whose signed-in user can be switched per request."""

    def __init__(self, fake: FakeDB, routers: list) -> None:
        self.fake = fake
        self.user: UserState | None = None
        app = FastAPI()
        for router in routers:
            app.include_router(router)
        app.dependency_overrides[auth.get_current_user] = self._current_user
        self.client = TestClient(app)

    def _current_user(self) -> UserState:
        assert self.user is not None, "sign in first"
        return self.user

    def as_(self, user: UserState) -> TestClient:
        self.user = user
        return self.client


def install(monkeypatch, fake: FakeDB) -> None:
    monkeypatch.setenv("BUSINESS_API_ENABLED", "true")
    monkeypatch.setattr(core, "_DB_OVERRIDE", fake)
