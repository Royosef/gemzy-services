"""Gemzy Business Phases 2-4: catalog import, batch runs, review, presets."""

from __future__ import annotations

import asyncio
import base64
import io
import zipfile
from typing import Any

import pytest
from PIL import Image

from server import generations
from server.business import engine, qc, storage
from server.business.routers import BUSINESS_ROUTERS
from server.generation_state import _TERMINAL_LISTENERS, get_job, reset_jobs
from server.schemas import CreateGenerationResponse
from server.tests.business_support import Session, add_business_org, add_user, install, make_db


def png(color=(200, 170, 60), size=(96, 96)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def env(monkeypatch):
    fake = make_db()
    for table, cols in (
        ("source_assets", ("org_id", "sha256")),
        ("batch_runs", ("org_id", "idempotency_key")),
        ("qc_evaluations", ("asset_id",)),
    ):
        fake.add_unique(table, *cols)
    install(monkeypatch, fake)
    blobs = storage.MemoryBlobStore()
    monkeypatch.setattr(storage, "_STORE_OVERRIDE", blobs)
    monkeypatch.setenv("GENERATION_CALLBACK_URL", "https://api.test")
    monkeypatch.setenv("GENERATION_SERVER_URL", "https://worker.test")
    monkeypatch.setenv("GENERATION_SHARED_SECRET", "")
    forwarded: list[dict[str, Any]] = []

    async def fake_forward(url: str, payload: dict[str, Any]) -> CreateGenerationResponse:
        forwarded.append(payload)
        return CreateGenerationResponse(id=payload["job"]["id"], status="queued")

    monkeypatch.setattr(generations, "_forward_generation_request", fake_forward)
    monkeypatch.setattr(generations, "get_client", lambda: fake)
    reset_jobs()
    _TERMINAL_LISTENERS.clear()
    engine.register()
    session = Session(fake, [*BUSINESS_ROUTERS, generations.router])
    owner = add_user(fake, "Owner")
    org = add_business_org(fake, owner, credits=10_000)
    fake.table("models").insert(
        {"id": "11111111-1111-1111-1111-111111111111", "slug": "ava", "name": "Ava", "plan": "Free", "gender": "female", "image_url": "https://cdn.test/ava.png"}
    ).execute()
    yield {"fake": fake, "s": session, "owner": owner, "org": org, "blobs": blobs, "forwarded": forwarded}
    reset_jobs()
    _TERMINAL_LISTENERS.clear()


def _base(env) -> str:
    return f"/business/v1/orgs/{env['org']['id']}"


def _import(env, kind: str, files: dict[str, bytes], csv_text: str | None = None, **extra) -> dict:
    client = env["s"].as_(env["owner"])
    created = client.post(
        f"{_base(env)}/imports",
        json={
            "kind": kind,
            "csv": csv_text,
            "files": [{"name": n, "contentType": "image/png" if kind != "zip" else "application/zip", "size": len(b)} for n, b in files.items()],
            **extra,
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    for spec, (name, data) in zip(env["fake"].rows("imports", id=body["id"])[0]["files_json"], files.items()):
        env["blobs"].put(spec["key"], data, "application/octet-stream")
    done = client.post(f"{_base(env)}/imports/{body['id']}/finalize")
    assert done.status_code == 202
    return client.get(f"{_base(env)}/imports/{body['id']}").json()


CSV = """sku,product_title,category,variant_key,source_filename_or_url,metal,stone
R-1-Y,Solitaire Ring,ring,yellow,ring_yellow.png,18k yellow gold,diamond
R-1-W,Solitaire Ring,ring,white,ring_white.png,18k white gold,diamond
E-1,Drop Earrings,earrings,,earrings.png,silver,
N-1,Pearl Necklace,neckwear,,missing.png,,
B-1,Bangle,bracelet,,https://example.com/b.png,,
R-1-Y,Other Ring,ring,x,ring_yellow.png,,
"""


def _catalog(env) -> dict:
    report = _import(
        env,
        "csv",
        {"ring_yellow.png": png((230, 190, 40)), "ring_white.png": png((220, 220, 225)), "earrings.png": png((180, 180, 190)), "extra.png": png((1, 2, 3))},
        CSV,
    )
    return report


def _workset(env) -> str:
    products = env["s"].as_(env["owner"]).get(f"{_base(env)}/products").json()["products"]
    created = env["s"].as_(env["owner"]).post(
        f"{_base(env)}/worksets", json={"name": "Spring", "items": [{"productId": p["id"]} for p in products]}
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


# ---------------------------------------------------------------------------
# Catalog
# ---------------------------------------------------------------------------


def test_csv_import_groups_variants_and_reports_problems(env):
    report = _catalog(env)

    assert report["state"] == "completed"
    r = report["report"]
    assert r["productsCreated"] == 2 and r["variantsCreated"] == 3 and r["imagesImported"] == 4
    codes = {e["code"] for e in r["errors"]}
    assert {"missing_image", "remote_url", "duplicate_sku"} <= codes
    assert {"unknown_category", "unreferenced_file"} <= {w["code"] for w in r["warnings"]}
    # Raw uploads are deleted after processing; sources stay org-prefixed.
    assert all(k.startswith(f"orgs/{env['org']['id']}/sources/") for k in env["blobs"].objects)
    ring = next(p for p in env["fake"].rows("products") if p["title"] == "Solitaire Ring")
    links = env["fake"].rows("source_asset_links", product_id=ring["id"])
    assert len(links) == 2 and all(l["variant_id"] for l in links)


def test_reimport_is_idempotent_and_dedups_images(env):
    _catalog(env)
    second = _catalog(env)

    assert second["report"]["productsCreated"] == 0
    assert second["report"]["imagesReused"] == 4
    assert len(env["fake"].rows("source_assets")) == 4
    assert len(env["fake"].rows("variants")) == 3


def test_invalid_and_unsafe_files_are_rejected(env):
    report = _import(env, "images", {"broken.png": b"not an image", "tiny_ring.png": png(size=(10, 10)), "gold_ring.png": png()})
    errors = {e["file"]: e["code"] for e in report["report"]["errors"]}
    assert errors == {"broken.png": "invalid_file", "tiny_ring.png": "invalid_file"}
    product = env["fake"].rows("products")[0]
    assert product["category"] == "ring"  # guessed from the file name

    evil = io.BytesIO()
    with zipfile.ZipFile(evil, "w") as archive:
        archive.writestr("../../etc/passwd.png", png())
    bad = _import(env, "zip", {"bad.zip": evil.getvalue()})
    assert bad["state"] == "failed" and bad["report"]["errors"][0]["code"] == "invalid_archive"


def test_zip_with_manifest(env):
    archive_bytes = io.BytesIO()
    with zipfile.ZipFile(archive_bytes, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("photos/a.png", png())
        archive.writestr("__MACOSX/._a.png", b"junk")
        archive.writestr("manifest.csv", "sku,product_title,category,source_filename_or_url\nA-1,Alpha,pendant,a.png\n")
    report = _import(env, "zip", {"catalog.zip": archive_bytes.getvalue()})

    assert report["state"] == "completed", report
    assert report["report"]["productsCreated"] == 1 and report["report"]["variantsCreated"] == 1


def test_catalog_is_org_scoped(env):
    _catalog(env)
    other_owner = add_user(env["fake"], "Other")
    other = add_business_org(env["fake"], other_owner, name="Other")
    product = env["fake"].rows("products")[0]

    assert env["s"].as_(other_owner).get(f"/business/v1/orgs/{other['id']}/products/{product['id']}").status_code == 404
    bad = env["s"].as_(other_owner).post(
        f"/business/v1/orgs/{other['id']}/worksets", json={"name": "x", "items": [{"productId": product["id"]}]}
    )
    assert bad.status_code == 400


# ---------------------------------------------------------------------------
# Quote, launch, engine
# ---------------------------------------------------------------------------


def _config(workset_id: str, **overrides) -> dict:
    return {
        "worksetId": workset_id,
        "slots": [{"templateKey": "packshot", "outputs": 1}, {"templateKey": "on_model", "outputs": 1}],
        "defaultQuality": "2K",
        "modelId": "11111111-1111-1111-1111-111111111111",
        "qcEnabled": True,
        **overrides,
    }


def test_quote_expands_variants_and_counts_credits(env):
    _catalog(env)
    workset_id = _workset(env)

    quote = env["s"].as_(env["owner"]).post(f"{_base(env)}/batches/quote", json=_config(workset_id)).json()

    # Ring (2 variants) + earrings (1 SKU) = 3 items x 2 slots.
    assert quote["items"] == 3 and quote["validItems"] == 3 and quote["slots"] == 6
    assert quote["generationCredits"] == 6 * 5 and quote["qcCredits"] == 6 and quote["totalCredits"] == 36
    assert quote["balance"] == 10_000


def test_on_model_requires_model(env):
    _catalog(env)
    workset_id = _workset(env)
    response = env["s"].as_(env["owner"]).post(f"{_base(env)}/batches/quote", json=_config(workset_id, modelId=None))
    assert response.status_code == 400


def test_run_limits_and_insufficient_credits(env):
    _catalog(env)
    workset_id = _workset(env)
    env["fake"].rows("organizations", id=env["org"]["id"])[0]["max_slots_per_run"] = 5
    too_big = env["s"].as_(env["owner"]).post(f"{_base(env)}/batches", json={**_config(workset_id), "name": "x", "idempotencyKey": "k-too-big"})
    assert too_big.status_code == 409 and too_big.json()["detail"]["code"] == "run_too_large"

    env["fake"].rows("organizations", id=env["org"]["id"])[0]["max_slots_per_run"] = 1000
    # Leave 30 credits: the run needs 36.
    env["fake"].rpcs["org_ledger_apply"](
        {"p_org_id": env["org"]["id"], "p_op_key": "drain", "p_kind": "adjust", "p_amount": -(10_000 - 30)}
    )
    poor = env["s"].as_(env["owner"]).post(f"{_base(env)}/batches", json={**_config(workset_id), "name": "x", "idempotencyKey": "k-poor-0001"})
    assert poor.status_code == 409 and poor.json()["detail"]["code"] == "insufficient_credits"
    assert env["fake"].rows("batch_runs") == [] and env["fake"].rows("batch_slots") == []
    assert _balance(env) == 30


def _launch(env, workset_id: str, key: str = "launch-0001", **overrides) -> dict:
    response = env["s"].as_(env["owner"]).post(
        f"{_base(env)}/batches", json={**_config(workset_id, **overrides), "name": "Spring drop", "idempotencyKey": key}
    )
    assert response.status_code == 201, response.text
    return response.json()


def _balance(env) -> int:
    return sum(r["amount"] for r in env["fake"].rows("org_credit_ledger", org_id=env["org"]["id"]))


def _deliver(env, payload: dict, image: bytes | None = None, *, fail: bool = False) -> None:
    job_id = payload["job"]["id"]
    client = env["s"].client
    if fail:
        client.post(f"/generations/{job_id}/events", json={"type": "failed", "error": "boom"})
        return
    client.post(
        f"/generations/{job_id}/events",
        json={"type": "result", "result": {"base64": base64.b64encode(image or png()).decode()}, "completedLooks": 1},
    )


def test_launch_is_idempotent_and_reserves_budget(env):
    _catalog(env)
    workset_id = _workset(env)
    first = _launch(env, workset_id)
    again = _launch(env, workset_id)

    assert first["id"] == again["id"]
    assert len(env["fake"].rows("batch_runs")) == 1
    assert len(env["fake"].rows("batch_slots", run_id=first["id"])) == 6
    assert _balance(env) == 10_000 - 36


def test_engine_respects_org_concurrency_and_completes_run(env, monkeypatch):
    monkeypatch.setattr(qc, "_call_evaluator", _fake_evaluator([{"check": "stones", "status": "pass", "severity": "low", "note": ""}]))
    _catalog(env)
    workset_id = _workset(env)
    env["fake"].rows("organizations", id=env["org"]["id"])[0]["max_concurrent_jobs"] = 2
    run = _launch(env, workset_id)

    asyncio.run(engine.dispatch_tick())
    assert len(env["forwarded"]) == 2
    first_payload = env["forwarded"][0]
    assert first_payload["job"]["priority"] == "batch"
    style = first_payload["request"]["style"]
    assert style["task_type"] in ("pure-jewelry", "on-model")
    assert "SHOT REQUIREMENTS" in style["creative_direction"]
    assert "PRODUCT FACTS (from the catalog)\nmetal:" in style["creative_direction"]
    assert first_payload["request"]["uploads"][0]["base64"]

    # Nothing more is sent while both slots are in flight.
    asyncio.run(engine.dispatch_tick())
    assert len(env["forwarded"]) == 2

    while True:
        pending = [p for p in env["forwarded"] if not p.get("_done")]
        for payload in pending:
            _deliver(env, payload)
            payload["_done"] = True
        asyncio.run(engine.engine_tick())
        state = env["s"].as_(env["owner"]).get(f"{_base(env)}/batches/{run['id']}").json()
        if state["state"] in ("completed", "completed_with_errors", "failed"):
            break
        assert len(env["forwarded"]) <= 6

    assert state["state"] == "completed"
    assert state["counts"]["ready"] == 6 and state["progress"] == 1.0
    # 6 x 5 generation + 6 x 1 qc consumed; nothing left reserved.
    assert state["consumedCredits"] == 36
    assert _balance(env) == 10_000 - 36
    assert len(env["fake"].rows("generated_assets")) == 6
    assert all(k.startswith(f"orgs/{env['org']['id']}/") for k in env["blobs"].objects)
    # Batch jobs never touch profile credits or the consumer job list.
    jobs = env["s"].as_(env["owner"]).get("/generations/jobs")
    assert jobs.status_code == 200 and jobs.json()["jobs"] == []
    assert get_job(env["fake"].rows("batch_slots")[0]["current_job_id"]).job_type == "batch"


def _fake_evaluator(findings):
    async def evaluator(payload):
        assert payload["references"] and payload["output"]["base64"]
        return {"available": True, "evaluatorVersion": "qc-test", "findings": findings, "summary": "ok"}

    return evaluator


def _run_all(env, *, fail_first: int = 0) -> None:
    failures = fail_first
    for _ in range(30):
        asyncio.run(engine.engine_tick())
        pending = [p for p in env["forwarded"] if not p.get("_done")]
        if not pending:
            if not env["fake"].rows("batch_slots", state="pending") and not env["fake"].rows("batch_slots", state="qc_pending"):
                return
            continue
        for payload in pending:
            payload["_done"] = True
            if failures > 0:
                failures -= 1
                _deliver(env, payload, fail=True)
            else:
                _deliver(env, payload)


def test_technical_failures_retry_free_then_fail(env, monkeypatch):
    monkeypatch.setenv("BUSINESS_SLOT_MAX_ATTEMPTS", "2")
    _catalog(env)
    workset_id = _workset(env)
    run = _launch(env, workset_id, slots=[{"templateKey": "packshot", "outputs": 1}], qcEnabled=False)
    slot_count = 3

    _run_all(env, fail_first=slot_count + 1)  # every slot fails once, one fails twice

    view = env["s"].as_(env["owner"]).get(f"{_base(env)}/batches/{run['id']}").json()
    assert view["state"] == "completed_with_errors"
    assert view["counts"]["ready"] == 2 and view["counts"]["failed"] == 1
    # Retries are free; the failed slot's reservation is returned.
    assert view["consumedCredits"] == 2 * 5
    assert _balance(env) == 10_000 - 10


def test_superseded_attempt_results_are_ignored(env):
    _catalog(env)
    workset_id = _workset(env)
    _launch(env, workset_id, slots=[{"templateKey": "packshot", "outputs": 1}], qcEnabled=False)
    asyncio.run(engine.dispatch_tick())
    stale = env["forwarded"][0]
    _deliver(env, stale, fail=True)  # attempt 1 fails -> slot back to pending
    asyncio.run(engine.dispatch_tick())  # attempt 2 dispatched
    _deliver(env, stale)  # late result for attempt 1

    assert env["fake"].rows("generated_assets") == []


def test_pause_resume_and_cancel_release_budget(env):
    _catalog(env)
    workset_id = _workset(env)
    run = _launch(env, workset_id, qcEnabled=False)
    client = env["s"].as_(env["owner"])

    assert client.post(f"{_base(env)}/batches/{run['id']}/pause").json()["state"] == "paused"
    asyncio.run(engine.dispatch_tick())
    assert env["forwarded"] == []
    assert client.post(f"{_base(env)}/batches/{run['id']}/resume").status_code == 200
    asyncio.run(engine.dispatch_tick())
    in_flight = len(env["forwarded"])
    assert in_flight == 4  # org cap

    cancelled = client.post(f"{_base(env)}/batches/{run['id']}/cancel").json()
    assert cancelled["state"] == "cancelling"
    for payload in env["forwarded"]:
        _deliver(env, payload)
    view = client.get(f"{_base(env)}/batches/{run['id']}").json()
    assert view["state"] == "cancelled"
    assert view["counts"]["ready"] == 4 and view["counts"]["cancelled"] == 2
    assert _balance(env) == 10_000 - 4 * 5


# ---------------------------------------------------------------------------
# Review, regenerate, export
# ---------------------------------------------------------------------------


def _completed_run(env, monkeypatch, findings=None) -> dict:
    monkeypatch.setattr(
        qc,
        "_call_evaluator",
        _fake_evaluator(findings or [{"check": "metal_color", "status": "issue", "severity": "high", "note": "Looks rose, not yellow."}]),
    )
    _catalog(env)
    workset_id = _workset(env)
    run = _launch(env, workset_id, slots=[{"templateKey": "hero", "outputs": 1}])
    _run_all(env)
    return run


def test_qc_findings_are_warnings_only_and_charged_separately(env, monkeypatch):
    run = _completed_run(env, monkeypatch)
    slots = env["s"].as_(env["owner"]).get(f"{_base(env)}/batches/{run['id']}/slots").json()["slots"]

    assert all(s["state"] == "ready" and s["reviewState"] == "pending" for s in slots)
    assert slots[0]["qcStatus"] == "warnings" and slots[0]["qcFindings"][0]["check"] == "metal_color"
    qc_units = sum(r["units"] for r in env["fake"].rows("org_credit_ledger", category="qc"))
    assert qc_units == 3


def test_qc_unavailable_never_blocks_or_charges(env, monkeypatch):
    async def down(payload):
        raise RuntimeError("evaluator down")

    monkeypatch.setattr(qc, "_call_evaluator", down)
    _catalog(env)
    run = _launch(env, _workset(env), slots=[{"templateKey": "hero", "outputs": 1}])
    _run_all(env)

    view = env["s"].as_(env["owner"]).get(f"{_base(env)}/batches/{run['id']}").json()
    assert view["state"] == "completed"
    assert not env["fake"].rows("org_credit_ledger", category="qc")
    assert _balance(env) == 10_000 - 15  # qc reservation returned


def test_review_binds_to_exact_asset_and_bulk_skips_ineligible(env, monkeypatch):
    run = _completed_run(env, monkeypatch)
    client = env["s"].as_(env["owner"])
    slots = client.get(f"{_base(env)}/batches/{run['id']}/slots").json()["slots"]
    first = slots[0]

    stale = client.post(f"{_base(env)}/slots/{first['id']}/review", json={"decision": "approve", "assetId": "00000000-0000-0000-0000-000000000000"})
    assert stale.status_code == 409
    ok = client.post(f"{_base(env)}/slots/{first['id']}/review", json={"decision": "approve", "assetId": first["assetId"]})
    assert ok.status_code == 200 and ok.json()["slot"]["reviewState"] == "approved"

    reviewer = add_user(env["fake"], "Rita")
    env["fake"].table("memberships").insert(
        {"id": "m-r", "org_id": env["org"]["id"], "user_id": reviewer.id, "role": "reviewer", "status": "active"}
    ).execute()
    bulk = env["s"].as_(reviewer).post(
        f"{_base(env)}/reviews/bulk", json={"slotIds": [s["id"] for s in slots] + ["not-a-slot"], "decision": "approve"}
    ).json()
    assert bulk == {"updated": 3, "skipped": 1}
    # Reviewers can't regenerate (that spends credits).
    assert env["s"].as_(reviewer).post(f"{_base(env)}/slots/{first['id']}/regenerate", json={"notes": "warmer"}).status_code == 403


def test_regenerate_with_notes_is_a_new_charge_and_keeps_history(env, monkeypatch):
    run = _completed_run(env, monkeypatch)
    client = env["s"].as_(env["owner"])
    slot = client.get(f"{_base(env)}/batches/{run['id']}/slots").json()["slots"][0]
    client.post(f"{_base(env)}/slots/{slot['id']}/review", json={"decision": "approve", "assetId": slot["assetId"]})
    before = _balance(env)

    quote = client.get(f"{_base(env)}/slots/{slot['id']}/regenerate/quote").json()
    assert quote == {"credits": 6, "generationCredits": 5, "qcCredits": 1}
    regen = client.post(f"{_base(env)}/slots/{slot['id']}/regenerate", json={"notes": "Make the metal warmer yellow gold"})
    assert regen.status_code == 200
    assert regen.json()["slot"]["reviewState"] == "pending"  # old approval no longer applies
    assert _balance(env) == before - 6

    env["forwarded"].clear()
    _run_all(env)
    retake = env["forwarded"][0]["request"]["style"]["creative_direction"]
    assert "REVIEWER NOTES FOR THIS RETAKE\nMake the metal warmer yellow gold" in retake
    assert retake.index("SHOT REQUIREMENTS") < retake.index("REVIEWER NOTES")
    detail = client.get(f"{_base(env)}/slots/{slot['id']}").json()
    assert len(detail["history"]) == 2 and sum(h["current"] for h in detail["history"]) == 1
    assert [r["decision"] for r in detail["reviews"]] == ["regenerate", "approve"]
    assert _balance(env) == before - 6  # fully used: 5 generation + 1 qc


def test_export_contains_only_approved_with_manifest(env, monkeypatch):
    run = _completed_run(env, monkeypatch)
    client = env["s"].as_(env["owner"])
    assert client.post(f"{_base(env)}/exports", json={"runId": run["id"]}).status_code == 409
    slots = client.get(f"{_base(env)}/batches/{run['id']}/slots").json()["slots"]
    for slot in slots[:2]:
        client.post(f"{_base(env)}/slots/{slot['id']}/review", json={"decision": "approve", "assetId": slot["assetId"]})

    created = client.post(f"{_base(env)}/exports", json={"runId": run["id"]})
    assert created.status_code == 202
    export = client.get(f"{_base(env)}/exports/{created.json()['id']}").json()
    assert export["state"] == "completed" and export["itemCount"] == 2 and export["downloadUrl"]
    key = env["fake"].rows("exports")[0]["storage_key"]
    with zipfile.ZipFile(io.BytesIO(env["blobs"].get(key))) as archive:
        names = archive.namelist()
        manifest = archive.read("manifest.csv").decode()
    assert "manifest.json" in names and len([n for n in names if n.endswith(".png")]) == 2
    assert "R-1-Y_hero_1.png" in names
    assert "prompt" not in manifest.lower() and "http" not in manifest.lower()


# ---------------------------------------------------------------------------
# Presets
# ---------------------------------------------------------------------------


def test_preset_versions_are_immutable_and_frozen_into_runs(env):
    _catalog(env)
    client = env["s"].as_(env["owner"])
    created = client.post(
        f"{_base(env)}/presets",
        json={"name": "Summer", "recipe": {"palette": "sun-bleached sand", "lighting": {"direction": "low warm sun"}, "exclusions": ["people"], "categories": {"ring": {"framing": "tight macro"}}}},
    ).json()
    preset_id = created["id"]
    assert created["hasDraft"] and created["currentVersionId"] is None

    published = client.post(f"{_base(env)}/presets/{preset_id}/publish").json()
    v1 = published["currentVersionId"]
    # Editing after publish creates v2 as a draft; v1 is untouched.
    edited = client.put(f"{_base(env)}/presets/{preset_id}/draft", json={"recipe": {"palette": "cold steel"}}).json()
    assert [v["version"] for v in edited["versions"]] == [2, 1]
    assert edited["versions"][1]["recipe"]["palette"] == "sun-bleached sand"
    # Stale revision is rejected.
    stale = client.put(f"{_base(env)}/presets/{preset_id}/draft", json={"recipe": {"palette": "x"}, "revision": 99})
    assert stale.status_code == 409

    # A draft can't be used in a real run.
    workset_id = _workset(env)
    draft_id = edited["versions"][0]["id"]
    assert client.post(f"{_base(env)}/batches/quote", json=_config(workset_id, presetVersionId=draft_id)).status_code == 400

    run = _launch(env, workset_id, presetVersionId=v1, slots=[{"templateKey": "hero", "outputs": 1}], qcEnabled=False)
    asyncio.run(engine.dispatch_tick())
    ring_payload = next(p for p in env["forwarded"] if "18k yellow gold" in p["request"]["style"]["creative_direction"])
    direction = ring_payload["request"]["style"]["creative_direction"]
    assert "BRAND LOOK" in direction and "sun-bleached sand" in direction and "tight macro" in direction
    assert direction.index("SHOT REQUIREMENTS") < direction.index("BRAND LOOK")
    assert ring_payload["request"]["style"]["creative_exclusions"] == "people"

    # Publishing v2 later doesn't change the launched run's slots.
    client.post(f"{_base(env)}/presets/{preset_id}/publish")
    slot = env["fake"].rows("batch_slots", run_id=run["id"])[0]
    assert slot["resolved_config"]["preset"]["recipe"]["palette"] == "sun-bleached sand"


def test_preset_preview_runs_draft_on_own_products(env):
    _catalog(env)
    client = env["s"].as_(env["owner"])
    preset = client.post(f"{_base(env)}/presets", json={"name": "Noir", "recipe": {"mood": "noir"}}).json()
    product = next(p for p in env["fake"].rows("products") if p["title"] == "Drop Earrings")

    preview = client.post(
        f"{_base(env)}/presets/{preset['id']}/preview",
        json={"items": [{"productId": product["id"]}], "templateKey": "hero", "idempotencyKey": "preview-0001"},
    )
    assert preview.status_code == 201, preview.text
    assert preview.json()["config"]["purpose"] == "preset_preview"
    # Preview collections are hidden from the collections list.
    assert client.get(f"{_base(env)}/worksets").json()["worksets"] == []
    asyncio.run(engine.dispatch_tick())
    assert "Mood: noir" in env["forwarded"][0]["request"]["style"]["creative_direction"]


def test_other_org_cannot_use_preset(env):
    client = env["s"].as_(env["owner"])
    preset = client.post(f"{_base(env)}/presets", json={"name": "Private"}).json()
    published = client.post(f"{_base(env)}/presets/{preset['id']}/publish").json()
    other_owner = add_user(env["fake"], "Other")
    other = add_business_org(env["fake"], other_owner, name="Other", credits=100)

    assert env["s"].as_(other_owner).get(f"/business/v1/orgs/{other['id']}/presets/{preset['id']}").status_code == 404
    assert env["s"].as_(other_owner).get(f"/business/v1/orgs/{other['id']}/presets").json()["presets"] == []
    assert published["currentVersionId"]


def test_large_sources_are_shrunk_for_dispatch(monkeypatch):
    monkeypatch.setattr(engine, "MAX_SOURCE_BYTES_FOR_DISPATCH", 1000)
    big = png(size=(3000, 1500))
    data, mime = engine.fit_for_generation(big, "image/png")

    with Image.open(io.BytesIO(data)) as img:
        assert max(img.size) == 2048 and img.size[0] / img.size[1] == pytest.approx(2.0, rel=0.01)
    assert mime == "image/jpeg"
    small = png()
    monkeypatch.setattr(engine, "MAX_SOURCE_BYTES_FOR_DISPATCH", 10_000_000)
    assert engine.fit_for_generation(small, "image/png") == (small, "image/png")


# ---------------------------------------------------------------------------
# Preset mood board, suggestions and preview history
# ---------------------------------------------------------------------------


def test_palette_colours_compile_and_are_validated(env):
    client = env["s"].as_(env["owner"])
    ok = client.post(f"{_base(env)}/presets", json={"name": "Sand", "recipe": {"paletteColors": ["#eeddcc", "#112233"]}})
    assert ok.status_code == 201, ok.text
    assert "Key colours: #EEDDCC, #112233" in ok.json()["compiledPreview"]["direction"]
    bad = client.post(f"{_base(env)}/presets", json={"name": "Bad", "recipe": {"paletteColors": ["red"]}})
    assert bad.status_code == 422


def test_mood_board_upload_limits_and_removal(env):
    client = env["s"].as_(env["owner"])
    preset = client.post(f"{_base(env)}/presets", json={"name": "Board"}).json()
    url = f"{_base(env)}/presets/{preset['id']}/references"
    added = client.post(url, files=[("files", (f"m{i}.png", png((i * 30, 90, 90), (2400, 1200)), "image/png")) for i in range(2)])
    assert added.status_code == 200, added.text
    refs = added.json()["references"]
    assert len(refs) == 2 and all(r["url"].startswith("https://read.test/orgs/") for r in refs)
    # Stored downscaled as JPEG, under the org's references area.
    key = env["fake"].rows("brand_presets", id=preset["id"])[0]["references_json"][0]["key"]
    assert key.startswith(f"orgs/{env['org']['id']}/references/{preset['id']}/")
    with Image.open(io.BytesIO(env["blobs"].get(key))) as img:
        assert img.format == "JPEG" and max(img.size) == 1600

    too_many = client.post(url, files=[("files", (f"x{i}.png", png(), "image/png")) for i in range(5)])
    assert too_many.status_code == 400
    not_image = client.post(url, files=[("files", ("x.png", b"nope", "image/png"))])
    assert not_image.status_code == 400

    removed = client.delete(f"{url}/{refs[0]['id']}")
    assert removed.status_code == 200 and len(removed.json()["references"]) == 1
    assert not env["blobs"].exists(key)


def test_extract_suggests_a_clean_recipe(env, monkeypatch):
    from server.business import presets

    client = env["s"].as_(env["owner"])
    preset = client.post(f"{_base(env)}/presets", json={"name": "Board"}).json()
    base = f"{_base(env)}/presets/{preset['id']}"
    assert client.post(f"{base}/extract").status_code == 409

    client.post(f"{base}/references", files=[("files", ("m.png", png(), "image/png"))])
    seen: list[dict] = []

    async def fake_extract(payload):
        seen.append(payload)
        return {
            "available": True,
            "summary": "Warm, calm stone.",
            "recipe": {
                "mood": "  calm   and warm ",
                "paletteColors": ["#eeddcc", "not-a-colour"],
                "lighting": {"direction": "left", "softness": "x" * 900},
                "exclusions": ["text", "", "logos"],
                "unexpected": "ignored",
            },
        }

    monkeypatch.setattr(presets, "_call_extractor", fake_extract)
    result = client.post(f"{base}/extract").json()
    assert result["available"] is True and len(seen[0]["images"]) == 1
    assert result["recipe"]["mood"] == "calm and warm"
    assert result["recipe"]["paletteColors"] == ["#EEDDCC"]
    assert len(result["recipe"]["lighting"]["softness"]) == 400
    assert result["recipe"]["exclusions"] == ["text", "logos"]
    # A suggestion only: the draft is unchanged.
    assert client.get(base).json()["versions"][0]["recipe"]["mood"] is None

    async def broken(_payload):
        return None

    monkeypatch.setattr(presets, "_call_extractor", broken)
    assert client.post(f"{base}/extract").json()["available"] is False


def test_preview_history_and_run_covers(env):
    _catalog(env)
    client = env["s"].as_(env["owner"])
    preset = client.post(f"{_base(env)}/presets", json={"name": "Noir", "recipe": {"mood": "noir"}}).json()
    product = next(p for p in env["fake"].rows("products") if p["title"] == "Drop Earrings")
    run = client.post(
        f"{_base(env)}/presets/{preset['id']}/preview",
        json={"items": [{"productId": product["id"]}], "templateKey": "hero", "idempotencyKey": "preview-0002"},
    ).json()
    slot = env["fake"].rows("batch_slots", run_id=run["id"])[0]
    asset_id = "22222222-2222-2222-2222-222222222222"
    key = f"orgs/{env['org']['id']}/generated/{asset_id}.png"
    env["fake"].table("generated_assets").insert(
        {"id": asset_id, "org_id": env["org"]["id"], "run_id": run["id"], "slot_id": slot["id"], "job_id": "j", "storage_key": key, "sha256": "x", "created_at": "2026-12-02T10:00:00+00:00"}
    ).execute()
    env["fake"].table("batch_slots").update({"current_asset_id": asset_id, "state": "ready"}).eq("id", slot["id"]).execute()

    previews = client.get(f"{_base(env)}/presets/{preset['id']}/previews").json()["previews"]
    assert len(previews) == 1
    assert previews[0]["version"] == 1 and previews[0]["draft"] is True
    assert previews[0]["images"][0]["url"] == f"https://read.test/{key}"
    assert previews[0]["images"][0]["productTitle"] == "Drop Earrings"

    runs = client.get(f"{_base(env)}/batches").json()["runs"]
    assert runs[0]["coverUrls"] == [f"https://read.test/{key}"]


def test_preset_list_carries_cover_art(env):
    client = env["s"].as_(env["owner"])
    preset = client.post(f"{_base(env)}/presets", json={"name": "Sand", "recipe": {"paletteColors": ["#EEDDCC"]}}).json()
    client.post(f"{_base(env)}/presets/{preset['id']}/references", files=[("files", ("m.png", png(), "image/png"))])
    listed = client.get(f"{_base(env)}/presets").json()["presets"][0]
    assert listed["paletteColors"] == ["#EEDDCC"]
    assert len(listed["coverUrls"]) == 1
