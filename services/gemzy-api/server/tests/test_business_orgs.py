"""Gemzy Business Phase 1: organizations, roles, invitations, ledger."""

from __future__ import annotations

import pytest

from server.business import core
from server.business.orgs_router import router
from server.tests.business_support import Session, add_business_org, add_user, install, make_db


@pytest.fixture
def env(monkeypatch):
    fake = make_db()
    install(monkeypatch, fake)
    monkeypatch.setattr("server.business.orgs_router._send_invitation_email", lambda *a, **k: False)
    return fake, Session(fake, [router])


def test_business_api_is_hidden_when_disabled(env, monkeypatch):
    fake, s = env
    user = add_user(fake, "Ana")
    monkeypatch.setenv("BUSINESS_API_ENABLED", "false")

    assert s.as_(user).get("/business/v1/me/orgs").status_code == 404


def test_me_orgs_creates_personal_org_once(env):
    fake, s = env
    user = add_user(fake, "Ana")

    first = s.as_(user).get("/business/v1/me/orgs").json()["orgs"]
    second = s.as_(user).get("/business/v1/me/orgs").json()["orgs"]

    assert len(first) == 1 and first[0]["kind"] == "personal" and first[0]["role"] == "owner"
    assert second[0]["id"] == first[0]["id"]
    assert len(fake.rows("organizations", owner_user_id=user.id, kind="personal")) == 1


def test_personal_org_cannot_use_business_features(env):
    fake, s = env
    user = add_user(fake, "Ana")
    org_id = s.as_(user).get("/business/v1/me/orgs").json()["orgs"][0]["id"]

    response = s.as_(user).post(f"/business/v1/orgs/{org_id}/brands", json={"name": "X"})

    assert response.status_code == 403


def test_other_org_is_not_found_not_forbidden(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    stranger = add_user(fake, "Stranger")
    org = add_business_org(fake, owner)

    for path in ("", "/brands", "/members", "/usage", "/audit"):
        assert s.as_(stranger).get(f"/business/v1/orgs/{org['id']}{path}").status_code == 404
    assert s.as_(stranger).get("/business/v1/orgs/not-a-uuid").status_code == 404


def test_member_list_and_permissions_by_role(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    reviewer = add_user(fake, "Rita")
    org = add_business_org(fake, owner, members=[(reviewer, "reviewer")])

    orgs = s.as_(reviewer).get("/business/v1/me/orgs").json()["orgs"]
    summary = next(o for o in orgs if o["id"] == org["id"])
    assert "reviews.approve" in summary["permissions"]
    assert "batches.run" not in summary["permissions"]

    members = s.as_(reviewer).get(f"/business/v1/orgs/{org['id']}/members").json()["members"]
    assert [m["role"] for m in members] == ["owner", "reviewer"]
    assert s.as_(reviewer).get(f"/business/v1/orgs/{org['id']}/usage").status_code == 403
    assert s.as_(reviewer).post(f"/business/v1/orgs/{org['id']}/brands", json={"name": "B"}).status_code == 403


def test_role_escalation_is_blocked(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    admin = add_user(fake, "Adam")
    admin2 = add_user(fake, "Ada")
    member = add_user(fake, "Mo")
    org = add_business_org(fake, owner, members=[(admin, "admin"), (admin2, "admin"), (member, "member")])
    ids = {m["user_id"]: m["id"] for m in fake.rows("memberships", org_id=org["id"])}
    base = f"/business/v1/orgs/{org['id']}/members"

    # Admin can't make someone admin, can't touch a peer admin or the owner, can't edit self.
    assert s.as_(admin).patch(f"{base}/{ids[member.id]}", json={"role": "admin"}).status_code == 403
    assert s.as_(admin).patch(f"{base}/{ids[admin2.id]}", json={"role": "member"}).status_code == 403
    assert s.as_(admin).patch(f"{base}/{ids[owner.id]}", json={"role": "member"}).status_code == 403
    assert s.as_(admin).patch(f"{base}/{ids[admin.id]}", json={"role": "member"}).status_code == 403
    # Member can't assign roles at all.
    assert s.as_(member).patch(f"{base}/{ids[admin.id]}", json={"role": "reviewer"}).status_code == 403
    # Admin can demote a member; owner can promote to admin.
    assert s.as_(admin).patch(f"{base}/{ids[member.id]}", json={"role": "reviewer"}).status_code == 200
    assert s.as_(owner).patch(f"{base}/{ids[member.id]}", json={"role": "admin"}).status_code == 200
    # "owner" is never assignable through role edits.
    assert s.as_(owner).patch(f"{base}/{ids[member.id]}", json={"role": "owner"}).status_code == 422


def test_last_owner_cannot_leave_and_transfer_works(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    member = add_user(fake, "Mo")
    org = add_business_org(fake, owner, members=[(member, "member")])
    ids = {m["user_id"]: m["id"] for m in fake.rows("memberships", org_id=org["id"])}
    base = f"/business/v1/orgs/{org['id']}"

    leave = s.as_(owner).delete(f"{base}/members/{ids[owner.id]}")
    assert leave.status_code == 409

    # Admins cannot transfer ownership.
    transfer = s.as_(owner).post(f"{base}/ownership/transfer", json={"membershipId": ids[member.id]})
    assert transfer.status_code == 200
    roles = {m["user_id"]: m["role"] for m in fake.rows("memberships", org_id=org["id"])}
    assert roles == {owner.id: "admin", member.id: "owner"}
    assert fake.rows("organizations", id=org["id"])[0]["owner_user_id"] == member.id
    assert s.as_(owner).delete(f"{base}/members/{ids[owner.id]}").status_code == 204
    assert {e["action"] for e in fake.rows("audit_events", org_id=org["id"])} >= {
        "org.ownership_transferred",
        "member.left",
    }


def test_invitation_flow_requires_matching_email_and_is_single_use(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    invitee = add_user(fake, "Ivy", "ivy@example.com")
    other = add_user(fake, "Oscar", "oscar@example.com")
    org = add_business_org(fake, owner)

    created = s.as_(owner).post(
        f"/business/v1/orgs/{org['id']}/invitations", json={"email": " IVY@example.com ", "role": "reviewer"}
    )
    assert created.status_code == 201
    token = created.json()["acceptUrl"].split("token=")[1]
    # The raw token is never stored.
    assert all(token not in str(row) for row in fake.rows("invitations"))

    assert s.as_(other).post("/business/v1/invitations/accept", json={"token": token}).status_code == 403
    accepted = s.as_(invitee).post("/business/v1/invitations/accept", json={"token": token})
    assert accepted.status_code == 200 and accepted.json()["role"] == "reviewer"
    replay = s.as_(invitee).post("/business/v1/invitations/accept", json={"token": token})
    assert replay.status_code == 404
    assert len(fake.rows("memberships", org_id=org["id"], user_id=invitee.id)) == 1


def test_admin_cannot_invite_admins_and_expired_invites_fail(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    admin = add_user(fake, "Adam")
    invitee = add_user(fake, "Ivy", "ivy@example.com")
    org = add_business_org(fake, owner, members=[(admin, "admin")])
    base = f"/business/v1/orgs/{org['id']}/invitations"

    assert s.as_(admin).post(base, json={"email": "x@example.com", "role": "admin"}).status_code == 403

    created = s.as_(admin).post(base, json={"email": "ivy@example.com", "role": "member"}).json()
    token = created["acceptUrl"].split("token=")[1]
    fake.rows("invitations", id=created["id"])[0]["expires_at"] = "2000-01-01T00:00:00+00:00"

    assert s.as_(invitee).post("/business/v1/invitations/accept", json={"token": token}).status_code == 404


def test_reinvite_revokes_previous_link(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    invitee = add_user(fake, "Ivy", "ivy@example.com")
    org = add_business_org(fake, owner)
    base = f"/business/v1/orgs/{org['id']}/invitations"

    first = s.as_(owner).post(base, json={"email": "ivy@example.com"}).json()["acceptUrl"].split("token=")[1]
    s.as_(owner).post(base, json={"email": "ivy@example.com"})

    assert s.as_(invitee).post("/business/v1/invitations/accept", json={"token": first}).status_code == 404
    assert len(s.as_(owner).get(base).json()["invitations"]) == 1


def test_brands_cannot_cross_orgs_and_last_brand_stays(env):
    fake, s = env
    owner = add_user(fake, "Owner")
    org_a = add_business_org(fake, owner, name="A")
    org_b = add_business_org(fake, owner, name="B")

    # Brand of org B addressed through org A's URL is not found.
    cross = s.as_(owner).patch(f"/business/v1/orgs/{org_a['id']}/brands/{org_b['brand_id']}", json={"name": "x"})
    assert cross.status_code == 404
    last = s.as_(owner).patch(f"/business/v1/orgs/{org_a['id']}/brands/{org_a['brand_id']}", json={"archived": True})
    assert last.status_code == 409


def test_admin_grants_credits_idempotently_and_usage_reports_them(env):
    fake, s = env
    staff = add_user(fake, "Staff", admin=True)
    owner = add_user(fake, "Owner")
    org = add_business_org(fake, owner)
    grant = {"amount": 500, "note": "Pilot", "idempotencyKey": "pilot-0001"}

    assert s.as_(owner).post(f"/business/v1/admin/orgs/{org['id']}/credits", json=grant).status_code == 403
    first = s.as_(staff).post(f"/business/v1/admin/orgs/{org['id']}/credits", json=grant)
    again = s.as_(staff).post(f"/business/v1/admin/orgs/{org['id']}/credits", json=grant)

    assert first.json()["balance"] == 500 and again.json()["balance"] == 500
    usage = s.as_(owner).get(f"/business/v1/orgs/{org['id']}/usage").json()
    assert usage["balance"] == 500 and usage["granted"] == 500
    negative = {"amount": -900, "note": "oops", "idempotencyKey": "pilot-0002"}
    assert s.as_(staff).post(f"/business/v1/admin/orgs/{org['id']}/credits", json=negative).status_code == 409


def test_admin_creates_business_org_with_owner(env):
    fake, s = env
    staff = add_user(fake, "Staff", admin=True)
    owner = add_user(fake, "Owner")

    created = s.as_(staff).post("/business/v1/admin/orgs", json={"name": "Lumen", "ownerUserId": owner.id})

    assert created.status_code == 201
    orgs = s.as_(owner).get("/business/v1/me/orgs").json()["orgs"]
    business = [o for o in orgs if o["kind"] == "business"]
    assert business and business[0]["role"] == "owner" and business[0]["businessEnabled"]


def test_charge_org_refuses_overdraft(env):
    fake, _ = env
    owner = add_user(fake, "Owner")
    org = add_business_org(fake, owner, credits=10)
    ctx = core.load_org_context(org["id"], owner)

    assert core.charge_org(ctx, op_key="run:1", amount=8, category="batch") == 2
    assert core.charge_org(ctx, op_key="run:1", amount=8, category="batch") == 2  # idempotent
    with pytest.raises(Exception) as exc:
        core.charge_org(ctx, op_key="run:2", amount=8, category="batch")
    assert getattr(exc.value, "status_code", None) == 409


def test_activity_filters_by_who_what_and_when(monkeypatch):
    from server.business.routers import BUSINESS_ROUTERS
    from server.tests.business_support import Session, add_business_org, add_user, install, make_db

    fake = make_db()
    install(monkeypatch, fake)
    session = Session(fake, BUSINESS_ROUTERS)
    owner = add_user(fake, "Owner")
    member = add_user(fake, "Member")
    org = add_business_org(fake, owner, members=[(member, "admin")])
    rows = [
        ("batch.launched", owner.id, "user", "2026-11-01T10:00:00+00:00"),
        ("review.approved", member.id, "user", "2026-11-15T10:00:00+00:00"),
        ("preset.published", member.id, "user", "2026-11-20T10:00:00+00:00"),
        ("billing.credits_granted", None, "admin", "2026-11-21T10:00:00+00:00"),
    ]
    for action, actor, actor_type, created in rows:
        fake.table("audit_events").insert(
            {"id": action, "org_id": org["id"], "action": action, "resource_type": "x", "actor_user_id": actor, "actor_type": actor_type, "change_json": {}, "created_at": created}
        ).execute()
    client = session.as_(owner)
    url = f"/business/v1/orgs/{org['id']}/audit"

    def actions(**params):
        body = client.get(url, params=params).json()
        return [e["action"] for e in body["events"]], body["total"]

    assert actions() == (["billing.credits_granted", "preset.published", "review.approved", "batch.launched"], 4)
    assert actions(actor=member.id)[0] == ["preset.published", "review.approved"]
    assert actions(actor="gemzy")[0] == ["billing.credits_granted"]
    assert actions(area="runs")[0] == ["review.approved", "batch.launched"]
    assert actions(area="presets", actor=member.id)[0] == ["preset.published"]
    assert actions(since="2026-11-15", until="2026-11-20")[0] == ["preset.published", "review.approved"]
    assert actions(limit=1, offset=1) == (["preset.published"], 4)
    assert client.get(url, params={"area": "nope"}).status_code == 400
    assert client.get(url, params={"since": "yesterday"}).status_code == 400
    assert client.get(url, params={"actor": "bob"}).status_code == 400
