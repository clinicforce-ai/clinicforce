"""Exercise authenticated durable checkout recovery with an isolated PostgreSQL schema."""

import asyncio
import os
from uuid import uuid4

import psycopg
import pytest
from fastapi.responses import JSONResponse
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.api.routers.staff_flow import staff_prebooking
from app.api.schemas.prebooking import PrebookingEstimateRequest, PrebookingEstimateResponse
from app.api.services import prebooking_jobs
from app.core import patient_store, prebooking_recovery_store as store
from app.insurance import prebooking_runtime, prebooking_transactions


@pytest.fixture
def isolated(monkeypatch):
    url = os.getenv("STAFF_TEST_DATABASE_URL")
    if not url:
        pytest.skip("A disposable PostgreSQL database is required")
    schema = "recovery_job_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setattr(patient_store, "DATABASE_URL", make_conninfo(url, options=f"-csearch_path={schema}"))
    monkeypatch.setattr(patient_store, "_schema_initialized", False)
    try:
        yield
    finally:
        with psycopg.connect(url, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_interactive_deadline_returns_pending_state_while_same_run_continues(monkeypatch, isolated):
    monkeypatch.setattr(prebooking_jobs, "INTERACTIVE_SECONDS", 0.01)
    calls = []
    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    value = PrebookingEstimateRequest(birth_date="1980-01-01", insurer_text="Aetna", payer_id="60054")

    async def run():
        release = asyncio.Event()

        async def calculate(request, staff, *, job_id):
            calls.append((job_id, request.insurer_text))
            await release.wait()
            return JSONResponse({"collection": {"amount_cents": 1390, "basis": "anticipated_services", "decision": "insured"}})

        monkeypatch.setattr(staff_prebooking, "execute_prebooking", calculate)
        import json
        first = json.loads((await prebooking_jobs.start(value, actor)).body)
        second = json.loads((await prebooking_jobs.start(value, actor)).body)
        job_id = first["recovery_job_id"]
        assert second["recovery_job_id"] == job_id
        PrebookingEstimateResponse.model_validate(first)
        from app.api.routers.patient_prebooking import _patient_view
        patient = _patient_view(first, "Example")
        assert patient["amount_cents"] is None and patient["decision"] == "pending"
        assert patient["recovery_job_id"] == job_id
        assert first["recovery_pending"] is True
        assert first["collection"]["amount_cents"] is None
        assert first["collection"]["decision"] == "pending"
        assert first["issues"] == []
        assert first.get("booking_readiness") is None
        assert first["collection"]["basis"] == "recovery_in_progress"
        assert first["collection"]["estimated_patient_responsibility_cents"] is None
        assert store.read(job_id, "outside", False, "example-clinic") is None
        assert store.read(job_id, "operator", False, "other") is None
        release.set()
        await asyncio.gather(*list(prebooking_jobs._tasks))
        assert store.read(job_id, "operator", False, "example-clinic")["result"]["collection"] == {
            "amount_cents": 1390, "basis": "anticipated_services", "decision": "insured"}
        assert calls == [(job_id, "Aetna")]
    asyncio.run(run())


@pytest.mark.parametrize("decision,expected", [("deferred", "unavailable"), ("partial", "partial")])
def test_uncontinuable_technical_deadline_preserves_only_supported_collection(monkeypatch, isolated, decision, expected):
    from app.api.routers.patient_prebooking import _patient_view
    import json

    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    value = PrebookingEstimateRequest(birth_date="1980-01-01", payer_id="example")

    async def calculate(*_args, **_kwargs):
        return JSONResponse({"collection": {"amount_cents": 0 if decision == "deferred" else 6000,
                                            "decision": decision, "reason": "Synthetic estimate"},
                             "benefit_review": {"stop_reason": "request_deadline"}})

    monkeypatch.setattr(staff_prebooking, "execute_prebooking", calculate)
    reply = json.loads(asyncio.run(prebooking_jobs.start(value, actor)).body)
    assert reply["collection"]["decision"] == expected
    assert reply["collection"]["amount_cents"] == (None if expected == "unavailable" else 6000)
    if expected == "unavailable":
        PrebookingEstimateResponse.model_validate(reply)
        assert "Review existing Stedi activity" in reply["collection"]["reason"]
        patient = _patient_view(reply, "Example")
        assert patient["amount_cents"] is None and patient["decision"] == "unavailable"


def test_reclaimed_run_reuses_receipts_and_never_repeats_an_uncertain_request(isolated):
    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    job, new = store.reserve({"birth_date": "1980-01-01"}, actor, "claim-test")
    assert new
    inquiries = []

    async def submit():
        inquiries.append("accepted")
        return {"outcome": "complete", "check_id": "ec_fixture"}

    async def interrupted():
        inquiries.append("interrupted")
        raise asyncio.CancelledError

    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id=job["id"]))
        try:
            await prebooking_transactions.recorded("eligibility", {"category": "30"}, submit)
            with pytest.raises(asyncio.CancelledError):
                await prebooking_transactions.recorded("eligibility", {"category": "98"}, interrupted)
        finally:
            prebooking_runtime.current.reset(token)
        with patient_store._connection() as db:
            db.execute("UPDATE prebooking_recovery_jobs SET lease_until = now() WHERE id = %s", (job["id"],))
        resumed = store.claim()
        assert resumed["attempts"] == 2 and resumed["id"] == job["id"]
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id=resumed["id"]))
        try:
            check = await prebooking_transactions.recorded("eligibility", {"category": "30"}, submit)
            uncertain = await prebooking_transactions.recorded("eligibility", {"category": "98"}, submit)
            different = await prebooking_transactions.recorded("eligibility", {"category": "73"}, submit)
        finally:
            prebooking_runtime.current.reset(token)
        assert check["check_id"] == different["check_id"] == "ec_fixture"
        assert uncertain["outcome"] == "unavailable"
        assert inquiries == ["accepted", "interrupted", "accepted"]
        store.finish(resumed, {"collection": {"amount_cents": 0, "basis": "clinic_claim_deferral"}})
        assert store.read(job["id"], "operator", False, "example-clinic")["result"]["collection"]["amount_cents"] == 0
    asyncio.run(run())


def test_checkpoint_continues_with_new_lease_and_clears_private_evidence(isolated):
    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    job, created = store.reserve({"birth_date": "1980-01-01"}, actor, "checkpoint")
    assert created
    snapshot = {"copay_preview": {"scope": "specialist", "amount_cents": 2500}, "phase": "checking_payer_rules", "evidence": {"synthetic": "bound"},
                "check_ids": ["ec_fixture"], "scopes": [["inspect_raw_271", "digest"]]}
    assert store.checkpoint(job["id"], job["attempts"], snapshot)
    assert store.read(job["id"], "operator", False, "example-clinic")["phase"] == "checking_payer_rules"
    assert store.read(job["id"], "operator", False, "example-clinic")["copay_preview"] == snapshot["copay_preview"]
    assert store.read(job["id"], "other", False, "example-clinic") is None
    assert store.defer(job, {"recovery_pending": True})
    resumed = store.claim()
    assert resumed["id"] == job["id"] and resumed["attempts"] == job["attempts"] + 1
    assert resumed["checkpoint"] == snapshot
    assert not store.checkpoint(job["id"], job["attempts"], {"phase": "stale"})
    store.finish(resumed, {"collection": {"amount_cents": 1390}})
    assert store.read(job["id"], "operator", False, "example-clinic")["copay_preview"] is None
    with patient_store._connection() as db:
        completed = db.execute("SELECT checkpoint,inputs,actor,state FROM prebooking_recovery_jobs WHERE id=%s",
                               (job["id"],)).fetchone()
    assert completed == {"checkpoint": {}, "inputs": {}, "actor": {}, "state": "complete"}


def test_public_price_job_and_versioned_document_cache(isolated):
    from app.core import prebooking_public_intelligence, prebooking_public_rate_store
    query = {'payer': 'example', 'network': 'in_network', 'version': 1, 'product': 'exampleplan', 'npi': '1234567890',
             'tin': '123456789', 'pos': '11', 'day': '2026-12-18', 'plan_ids': ['123456789'], 'codes': ['95886']}
    assert prebooking_public_rate_store.enqueue('example-key', query)['state'] == 'pending'
    job = prebooking_public_rate_store.claim()
    assert job['query'] == query
    assert prebooking_public_rate_store.claim() is None
    result = {'status': 'complete', 'rates': {'95886': 12599}}
    prebooking_public_rate_store.finish(job, result)
    assert prebooking_public_rate_store.enqueue('example-key', query)['result'] == result
    assert prebooking_public_rate_store.matching('example', 'exampleplan', '1234567890', '123456789', '11', '2026-12-18', ['123456789'])[0]['result'] == result
    assert not prebooking_public_rate_store.matching('example', 'exampleplan', '1234567890', '123456789', '22', '2026-12-18', ['123456789'])
    prebooking_public_intelligence.remember('https://example.org/eoc.pdf', 'example-digest', ['Public text'])
    assert prebooking_public_intelligence.recent('https://example.org/eoc.pdf')['pages'] == ['Public text']
    prebooking_public_intelligence.remember('https://example.org/scanned.pdf', 'scan-digest', ['Cover', None, None])
    prebooking_public_intelligence.remember('https://example.org/scanned.pdf', 'scan-digest', [None, 'Page 2', None])
    assert prebooking_public_intelligence.recent('https://example.org/scanned.pdf')['pages'] == ['Cover', 'Page 2', None]
    rules = {'status': 'rules_recovered', 'sources': [{'sha256': 'example-digest'}]}
    prebooking_public_intelligence.remember_plan('H1234-001-000', '2026', 'Example', 'all', rules)
    assert prebooking_public_intelligence.plan_rules('H1234-001-000', '2026', 'Example', 'all') == rules


def test_payer_answers_recalculate_only_the_bound_staff_estimate(monkeypatch, isolated):
    import httpx
    from fastapi import FastAPI

    from app.api.routers import staff
    from app.insurance import prebooking_collection, prebooking_verified_answers
    from testing.synthetic_policy import ADVANCE_POLICY

    owner = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    current_actor = dict(owner)

    async def actor(_request):
        return current_actor

    monkeypatch.setattr(staff, "require_staff", actor)
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    terms = {"active": True, "coverage_level": "individual", "network_status": "in_network",
             "deductible_applies": True, "deductible_pool": "member-deductible", "oop_pool": "member-oop",
             "copay_id": "member-zero-copay", "copay_cents": 0, "coinsurance_id": "member-20-percent",
             "coinsurance_percent": "20", "cost_share_sequence": "deductible_first"}
    lines = [{"id": code, "code": code, "units": 1, "unit_allowed_cents": 10000,
              "allowed_basis": "clinic_contract", "rate_resolution": {"status": "RESOLVED"},
              "rate_id": "exact-fee-" + code, "benefits": terms,
              "_arrival_scenario_rules": {"cost_share": "payer_returned"}} for code in ("99213", "11102")]
    financial_scope = prebooking_verified_answers.scope(lines)
    assert financial_scope and set(financial_scope["fields"]) == {"deductible_remaining_cents", "oop_remaining_cents"}
    financial_scope.update(payer_id="synthetic-payer", paid_cents=1000)

    def completed_job(as_actor, fingerprint):
        job, created = store.reserve({}, as_actor, fingerprint)
        assert created
        original = {"coverage": {"status": "active_today"}, "network_status": "in_network",
                    "lines": [{"code": row["code"]} for row in lines],
                    "collection": {"amount_cents": 0, "decision": "deferred"},
                    "payer_answer_verification": {"verification_token": job["id"]}}
        store.finish({**job, "payer_answer_scope": financial_scope}, original)
        return job

    staff_job = completed_job(owner, "payer-answer-staff")
    portal_job = completed_job({**owner, "patient_self_service": True}, "payer-answer-portal")
    body = {"verification_token": staff_job["id"], "reference": "synthetic-provider-call-01",
            "deductible_remaining_cents": 3000, "oop_remaining_cents": 5000}
    app = FastAPI()
    app.include_router(staff.router)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            endpoint = "/api/staff/prebooking-estimate/payer-answers"
            current_actor["id"] = "other-operator"
            assert (await client.post(endpoint, json=body)).status_code == 404
            current_actor.update(owner, practice_id="other-clinic")
            assert (await client.post(endpoint, json=body)).status_code == 404
            current_actor.update(owner)
            assert (await client.post(endpoint, json={**body, "verification_token": portal_job["id"]})).status_code == 404

            missing = {key: value for key, value in body.items() if key != "oop_remaining_cents"}
            assert (await client.post(endpoint, json=missing)).status_code == 422
            assert store.read(staff_job["id"], owner["id"], False, owner["practice_id"])["result"]["collection"]["amount_cents"] == 0

            recorded = await client.post(endpoint, json=body)
            assert recorded.status_code == 200, recorded.text
            result = recorded.json()
            assert recorded.headers["cache-control"] == "no-store"
            assert result["collection"]["amount_cents"] == 4000
            assert result["collection"]["estimated_patient_responsibility_cents"] == 5000
            assert result["plan_total_cents"] == 15000
            assert [row["patient_cents"] for row in result["lines"]] == [4400, 600]
            assert result["payer_answer_verification"] is None
            assert body["reference"] not in recorded.text

            repeated = await client.post(endpoint, json=body)
            assert repeated.status_code == 200 and repeated.json() == result
            assert (await client.post(endpoint, json={**body, "oop_remaining_cents": 4999})).status_code == 404
            assert store.read(staff_job["id"], owner["id"], False, owner["practice_id"])["result"] == result

    asyncio.run(check())


def test_durable_staff_job_offers_and_records_confirmed_cost_sharing(monkeypatch, isolated):
    import json
    import httpx
    from fastapi import FastAPI
    from app.api.routers import staff
    from app.insurance import prebooking_collection, prebooking_verified_answers
    from testing.synthetic_policy import ADVANCE_POLICY

    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    terms = {"active": True, "coverage_level": "individual", "network_status": "in_network",
             "service_coverage_confirmed": True, "deductible_applies": False, "oop_id": "medical-cap",
             "oop_remaining_cents": 9000, "copay_cents": 0, "copay_id": "verified-no-copay",
             "coinsurance_percent": None}
    line = {"id": "single", "code": "99213", "units": 1, "unit_allowed_cents": 10000,
            "allowed_basis": "clinic_contract", "rate_resolution": {"status": "RESOLVED"},
            "rate_id": "exact-fee", "benefits": terms, "_arrival_scenario_rules": {"cost_share": "payer_returned"}}
    scope = prebooking_verified_answers.scope([line])
    assert scope and scope["fields"] == ["coinsurance_basis_points"]
    scope.update(payer_id="example", paid_cents=500)
    calculate_calls = []

    async def calculate(_value, _actor, *, job_id):
        calculate_calls.append(job_id)
        return JSONResponse({"coverage": {"status": "active_today"}, "network_status": "in_network",
            "lines": [{"code": "99213", "units": 1, "benefits": terms}], "financial_gaps": ["cost_sharing"],
            "collection": {"amount_cents": 0, "decision": "deferred"}, "payer_call": {"script": "Verify the applicable percentage."},
            "_payer_answer_scope": scope})

    async def authenticate(_request):
        return actor

    monkeypatch.setattr(staff_prebooking, "execute_prebooking", calculate)
    monkeypatch.setattr(staff, "require_staff", authenticate)
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: ADVANCE_POLICY)
    app = FastAPI()
    app.include_router(staff.router)

    async def run():
        prepared = json.loads((await prebooking_jobs.start(PrebookingEstimateRequest(
            birth_date="1980-01-01", payer_id="example", insurer_text="Example"), actor)).body)
        verification = prepared["payer_answer_verification"]
        assert verification["coinsurance"] and not verification["copay"]
        assert not verification["deductible"] and "_payer_answer_scope" not in prepared
        body = {"verification_token": verification["verification_token"], "reference": "synthetic-provider-quote",
                "coinsurance_basis_points": 2000}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/staff/prebooking-estimate/payer-answers", json=body)
            assert response.status_code == 200, response.text
            recalculated = response.json()
            assert recalculated["collection"]["estimated_patient_responsibility_cents"] == 2000
            assert recalculated["collection"]["amount_cents"] == 1500
            assert recalculated["lines"][0]["benefits"]["coinsurance_percent"] == "20"
            assert body["reference"] not in response.text
            assert (await client.post("/api/staff/prebooking-estimate/payer-answers", json=body)).json() == recalculated
        assert calculate_calls == [verification["verification_token"]]

    asyncio.run(run())


def test_retryable_worker_source_failure_resumes_with_existing_receipt(monkeypatch, isolated):
    import json
    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    value = PrebookingEstimateRequest(birth_date="1980-01-01", payer_id="example")
    submissions, leases = [], []

    async def calculate(request, staff, *, job_id):
        execution = prebooking_runtime.Execution({}, job_id=job_id, job_attempt=staff["_recovery_attempt"])
        token = prebooking_runtime.current.set(execution)
        try:
            async def submit():
                submissions.append(job_id)
                return {"outcome": "complete", "check_id": "ec_fixture"}
            assert (await prebooking_transactions.recorded("eligibility", {"category": "30"}, submit))["check_id"] == "ec_fixture"
            leases.append(execution.job_attempt)
            if execution.job_attempt == 1:
                raise psycopg.OperationalError("temporary calculation store unavailable")
            return JSONResponse({"collection": {"amount_cents": 6000, "decision": "partial"}})
        finally:
            prebooking_runtime.current.reset(token)

    monkeypatch.setattr(staff_prebooking, "execute_prebooking", calculate)
    monkeypatch.setattr(store, "authorized_actor", lambda _: actor)

    async def run():
        first = json.loads((await prebooking_jobs.start(value, actor)).body)
        assert first["collection"]["decision"] == "pending"
        job = store.claim()
        assert first["recovery_job_id"] == job["id"]
        result = json.loads((await prebooking_jobs._execute(job, reclaimed=True)).body)
        assert result["collection"]["amount_cents"] == 6000
        assert submissions == [job["id"]] and leases == [1, 2]
    asyncio.run(run())


def test_planning_answer_reuses_only_exact_receipts_owner_and_date_bound(isolated):
    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    inputs = {"birth_date": "1980-01-01", "service_date": "2026-12-21", "member_id": "SYNTHETIC-1", "relationship": "self"}
    first, _ = store.reserve(inputs, actor, "initial")
    calls = []

    async def submit():
        calls.append("paid")
        return {"outcome": "complete", "check_id": "ec_fixture"}

    async def inquiry(job, category):
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id=job["id"]))
        try:
            return await prebooking_transactions.recorded("eligibility", {"category": category}, submit)
        finally:
            prebooking_runtime.current.reset(token)

    asyncio.run(inquiry(first, "30"))
    question = {"planning_question": "Which visit?", "planning_resume_job_id": first["id"],
                "patient_birth_date": inputs["birth_date"], "checked_on": inputs["service_date"]}
    store.finish({**first, "planning_scope": store.planning_scope(inputs, question)}, question)
    answer = {**inputs, "planning_resume_job_id": first["id"], "reason": "Office visit planned"}
    with pytest.raises(store.PlanningContinuationUnavailable):
        store.reserve(answer, {**actor, "id": "someone-else"}, "wrong-owner")
    with pytest.raises(store.PlanningContinuationUnavailable):
        store.reserve({**answer, "service_date": "2026-12-22"}, actor, "wrong-day")
    for altered in ({"member_id": "SYNTHETIC-2"}, {"relationship": "dependent"},
                    {"planning_resume_job_id": "-" * 36}):
        with pytest.raises(store.PlanningContinuationUnavailable):
            store.reserve({**answer, **altered}, actor, "wrong-scope")
    second, created = store.reserve(answer, actor, "answer")
    assert created
    asyncio.run(inquiry(second, "30"))
    asyncio.run(inquiry(second, "98"))
    assert calls == ["paid", "paid"]
    complete = {"collection": {"decision": "insured"}, "planning_resume_job_id": second["id"],
                "patient_birth_date": inputs["birth_date"], "checked_on": inputs["service_date"],
                "eligibility_verification": "verified_active", "patient_registration": {"member_id": "SYNTHETIC-1"},
                "check_ids": ["ec_fixture"]}
    store.finish({**second, "planning_scope": store.planning_scope(answer, complete)}, complete)
    repeated, created = store.reserve(answer, actor, "answer")
    assert repeated["id"] == second["id"] and not created
    third, created = store.reserve({**answer, "planning_resume_job_id": second["id"], "reason": "Updated clinician scope"}, actor, "third")
    assert created
    asyncio.run(inquiry(third, "30"))
    asyncio.run(inquiry(third, "98"))
    assert calls == ["paid", "paid"]
    store.finish(third, {"collection": {"decision": "insured"}})
    with patient_store._connection() as db:
        assert db.execute("SELECT count(*) AS n FROM prebooking_recovery_transactions WHERE job_id=%s",
                          (third["id"],)).fetchone()["n"] == 0


def test_planning_missing_member_requires_verified_exact_patient_names():
    profile = {"given_name": "Pat", "family_name": "Example", "relationship": "self"}
    result = {"patient_given_name": "Pat", "patient_family_name": "Example",
              "patient_registration": {"member_id": "SYNTHETIC"}, "eligibility_verification": "verified_active"}
    assert store.planning_scope({}, result) is None
    assert store.planning_scope(profile, {**result, "eligibility_verification": "unverified"}) is None
    assert store.planning_scope(profile, {**result, "patient_given_name": "Other"}) is None
    scope = store.planning_scope(profile, result)
    assert store._same_planning_identity(scope, profile)
    assert store._same_planning_identity(scope, {**profile, "member_id": "SYNTHETIC"})
    assert not store._same_planning_identity(scope, {**profile, "member_id": "OTHER"})
    assert not store._same_planning_identity(scope, {**profile, "family_name": "Other"})


def test_nonempty_provisional_partial_result_resumes_exact_inquiries(monkeypatch, isolated):
    import json

    actor = {"practice_id": "example-clinic", "id": "operator", "practice_name": "Example"}
    value = PrebookingEstimateRequest(birth_date="1980-01-01", member_id="SYNTHETIC", payer_id="example",
        service_date="2026-12-21", selected_services=[{"code": "99213", "units": 1}, {"code": "95909", "units": 1}])
    calls = []

    async def calculate(request, _staff, *, job_id):
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}, job_id=job_id))
        try:
            for category in ["30", "98"] + (["73"] if request.reason else []):
                async def submit():
                    calls.append(category)
                    return {"outcome": "complete"}
                await prebooking_transactions.recorded("eligibility", {"category": category}, submit)
        finally:
            prebooking_runtime.current.reset(token)
        return JSONResponse({"patient_birth_date": "1980-01-01", "checked_on": "2026-12-21",
            "collection": {"amount_cents": 500, "decision": "insured" if request.reason else "partial",
                           "basis": "independent_component", "estimated_patient_responsibility_cents": 500 if request.reason else None},
            **({} if request.reason else {"planning_question": "Confirm study count", "planning_provisional": True})})

    monkeypatch.setattr(staff_prebooking, "execute_prebooking", calculate)
    first = json.loads(asyncio.run(prebooking_jobs.start(value, actor)).body)
    assert first["planning_resume_job_id"] and first["collection"]["decision"] == "partial"
    second = json.loads(asyncio.run(prebooking_jobs.start(value.model_copy(update={"planning_resume_job_id": first["planning_resume_job_id"],
        "reason": "Confirmed testing scope"}), actor)).body)
    assert second["collection"]["decision"] == "insured"
    assert calls == ["30", "98", "73"]


def test_verified_route_and_provider_context_continuation():
    inputs = {"member_id": "ORIGINAL", "payer_id": "old", "insurer_text": "Original plan",
              "network_context_id": "office-A", "relationship": "self"}
    result = {"eligibility_verification": "verified_active", "patient_registration": {"member_id": "CORRECTED"},
              "payer_route_id": "new", "payer": "Corrected plan"}
    scope = store.planning_scope(inputs, result)
    changed = {**inputs, "payer_id": "new", "insurer_text": "Corrected plan", "member_id": "CORRECTED"}
    assert store._same_planning_identity(scope, changed)
    for invalid in ({"payer_id": "other"}, {"insurer_text": "Other"}, {"member_id": "Other"},
                    {"network_context_id": "office-B"}):
        assert not store._same_planning_identity(scope, {**changed, **invalid})
