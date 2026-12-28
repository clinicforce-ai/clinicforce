import asyncio
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import psycopg
import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.api.routers import patient_prebooking
from app.api.settings import PUBLIC_BASE_URL
from app.insurance import prebooking_cash, prebooking_collection, prebooking_ecw, prebooking_good_faith, prebooking_recovery


@pytest.mark.parametrize("history,outcome,reason", [
    (psycopg.errors.QueryCanceled("sensitive fixture SQL"), "unavailable", "identity_source_unavailable"),
    (([], False), "missing", "identity_not_found"),
    (([{"given_name": "First", "family_name": "Example"}, {"given_name": "Second", "family_name": "Example"}], False),
     "conflict", "identity_conflict"),
])
def test_prebooking_identity_outcome_preserves_source_failure(monkeypatch, history, outcome, reason):
    from app.insurance import prebooking_identity

    events = []
    def read(*_):
        if isinstance(history, Exception):
            raise history
        return history
    monkeypatch.setattr(prebooking_identity, "_history", read)
    monkeypatch.setattr(prebooking_identity, "_recent", lambda *_: [])
    monkeypatch.setattr(prebooking_identity, "_intake_names", lambda *_: [])
    monkeypatch.setattr(prebooking_ecw, "corroborate", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_identity, "collection_event", lambda event, **values: events.append(values))
    result = asyncio.run(prebooking_identity.resolve("clinic", {"member_id": "SYNTHETIC", "birth_date": "1980-01-01"},
                                                     {"stediId": "EXAMPLE"}, "2026-12-17"))
    assert result.outcome == outcome and result.details is None
    assert (events[-1]["source"], events[-1]["reason_code"]) == ("identity_resolution", reason)
    if outcome == "unavailable":
        assert any(event.get("reason_code") == "identity_db_statement_timeout" for event in events)
        assert "sensitive fixture SQL" not in str(events)


def test_prebooking_stedi_diagnostics_record_aaa_without_payer_payload(monkeypatch):
    events = []
    monkeypatch.setattr(prebooking_recovery, "collection_event",
        lambda event, **values: events.append((event, values)))
    gateway = SimpleNamespace(check=AsyncMock(return_value={"outcome": "payer_error",
        "payload": {"errors": [{"code": "73", "description": "sensitive fixture payer payload"}]}}))
    asyncio.run(prebooking_recovery.check(gateway,
        {"given_name": "Synthetic", "family_name": "Patient", "birth_date": "1980-01-01", "member_id": "SYNTHETIC"},
        {"stediId": "EXAMPLE"}, {"npi": "1234567893"}, None, []))
    assert ("prebooking_payer_rejection", {
        "stage": "eligibility", "source": "stedi", "outcome": "payer_rejected",
        "status": "aaa_73", "reason_code": "patient_identity"}) in events
    assert "sensitive fixture payer payload" not in str(events)


def test_retry_honors_payer_followup_and_does_not_repeat_an_uncertain_submission():
    details = {"given_name": "Casey", "family_name": "Example", "birth_date": "1980-01-01"}
    payer = {"stediId": "SYNTHETIC"}
    provider = {"npi": "1234567893"}
    unavailable = {"outcome": "unavailable", "http_status": 504}
    client = SimpleNamespace(check=AsyncMock(return_value=unavailable))
    assert asyncio.run(prebooking_recovery.check(client, details, payer, provider, None, [], retry=True)) == unavailable
    assert client.check.await_count == 1
    assert not prebooking_recovery._retryable({"http_status": 429, "payload": {
        "errors": [{"code": "42", "followupAction": "Resubmission Not Allowed"}]}})
    assert prebooking_recovery._retryable({"http_status": 429, "payload": {
        "errors": [{"code": "42", "followupAction": "Resubmission Allowed"}]}})


def test_self_pay_does_not_substitute_for_unresolved_insurance(monkeypatch):
    schedule = {"id": "cash", "filename": "Synthetic cash schedule", "effective_from": "2026-01-01",
                "rows": [{"code": "99213", "cash_cents": 15000}]}
    monkeypatch.setattr(prebooking_cash.practice_prices, "current", lambda *_: schedule)
    selected = [{"id": "office", "code": "99213", "units": 1}]
    base = {"collection": {"amount_cents": None}, "coverage": {"status": "needs_review"}}
    payer = {"displayName": "Example Commercial"}
    assert prebooking_cash.finalize(base, "clinic", payer, "2027-01-15", selected)["collection"]["decision"] == "deferred"
    chosen = prebooking_cash.finalize({**base, "payment_preference": "self_pay"},
                                     "clinic", payer, "2027-01-15", selected)
    assert chosen["collection"]["decision"] == "self_pay"
    assert chosen["self_pay_items"] == [{"code": "99213", "units": 1, "amount_cents": 15000}]
    protected = prebooking_cash.finalize({**base, "payment_preference": "self_pay", "qmb_protected": True},
                                        "clinic", payer, "2027-01-15", selected)
    assert protected["collection"]["amount_cents"] == 0


def test_payer_policy_overrides_cash_reference_for_insurance(monkeypatch):
    monkeypatch.setattr(prebooking_collection, "configured_policy",
                        lambda *_: {"mode": "collect_verified_copay"})
    cash_lookup = AsyncMock()
    monkeypatch.setattr(prebooking_cash, "quote", cash_lookup)
    decision = prebooking_cash.finalize({"collection": {"amount_cents": None}},
        "clinic", {"stediId": "EXAMPLE", "displayName": "Example Health"}, "2027-01-15",
        [{"code": "99213", "units": 1}])
    assert decision["collection"]["amount_cents"] == 0
    cash_lookup.assert_not_called()


def test_good_faith_estimate_requires_the_organization_and_service_location(monkeypatch):
    monkeypatch.setattr(prebooking_good_faith.ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(prebooking_good_faith.commercial_store, "list_networks", lambda *_: [
        {"status": "verified", "place_of_service": "11", "location_id": "synthetic-office",
         "billing_npi": "1234567893", "organization_name": "Example Clinic", "tin": "12-3456789"}])
    monkeypatch.setattr(prebooking_good_faith, "_location", AsyncMock(return_value={
        "address": {"line": ["100 Example St"], "city": "Example", "state": "TX", "postalCode": "75000"},
        "telecom": [{"system": "phone", "value": "800-555-0142"}],
    }))
    organization = AsyncMock(return_value=True)
    monkeypatch.setattr(prebooking_good_faith, "_organizational_npi", organization)
    args = ({"id": "clinic", "npi": "1234567893"},
            SimpleNamespace(given_name="Casey", family_name="Example", birth_date="1980-01-01"),
            "2027-01-15", "Office visit", [{"code": "99213", "amount_cents": 15000, "units": 1}], 15000)
    written = asyncio.run(prebooking_good_faith.estimate(*args))
    assert written["organization"] == "Example Clinic" and written["service_date"] == "2027-01-15"
    organization.return_value = False
    assert asyncio.run(prebooking_good_faith.estimate(*args)) is None


def test_patient_route_owns_plan_and_returns_only_the_decision(monkeypatch):
    async def run():
        profile = SimpleNamespace(patient_id="patient", given_name="Casey", family_name="Example", birth_date="1980-01-01")
        session = AsyncMock(return_value=profile)
        monkeypatch.setattr(patient_prebooking, "_profile", session)
        monkeypatch.setattr(patient_prebooking, "_linked_card", lambda *_: {})
        monkeypatch.setattr(patient_prebooking.clinic_store, "get_public_clinic",
                            lambda _: {"id": "clinic", "name": "Example Clinic"})
        monkeypatch.setattr(patient_prebooking.clinic_store, "allow_action", lambda *_: True)
        monkeypatch.setattr(patient_prebooking, "plan", lambda *_: {
            "groups": [{"codes": [{"code": "99213", "selected_by_default": True, "default_units": 1}]}],
            "planning": {"source": "office_baseline"},
        })
        decide = AsyncMock(return_value=JSONResponse({"collection": {"amount_cents": 3000, "decision": "partial"},
                                                      "patient_registration": {"member_id": "PRIVATE"}}))
        monkeypatch.setattr(patient_prebooking, "estimate_prebooking", decide)
        app = FastAPI()
        app.include_router(patient_prebooking.router)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                     headers={"Origin": PUBLIC_BASE_URL}) as client:
            route = "/api/patient/prebooking/check"
            body = {"clinic_npi": "1234567893", "reason": "Office visit"}
            result = await client.post(route, json={**body, "insurer": "Example", "member_id": "SYNTHETIC"})
            assert result.status_code == 200, result.text
            assert result.json()["amount_cents"] == 3000
            assert "PRIVATE" not in result.text and result.headers["cache-control"] == "no-store"
            value, actor = decide.await_args.args
            assert value.given_name == "Casey" and value.selected_services[0].code == "99213"
            assert value.service_date is None and value.payment_preference == "insurance"
            assert value.subscriber_given_name == "" and value.relationship == "self"
            assert actor["patient_self_service"] is True
            dependent = {**body, "insurer": "Example", "member_id": "SYNTHETIC",
                         "relationship": "dependent", "subscriber_given_name": "Pat",
                         "subscriber_family_name": "Policyholder", "subscriber_birth_date": "1965-02-02"}
            result = await client.post(route, json=dependent)
            assert result.status_code == 200, result.text
            value, actor = decide.await_args.args
            assert value.given_name == "Casey" and value.relationship == "dependent"
            assert value.subscriber_given_name == "Pat" and value.subscriber_family_name == "Policyholder"
            assert value.subscriber_birth_date.isoformat() == "1965-02-02"
            assert "Policyholder" not in result.text
            before = decide.await_count
            result = await client.post(route, json={**body, "relationship": "dependent"})
            assert result.status_code == 422 and decide.await_count == before
    asyncio.run(run())



def test_ecw_member_and_birth_date_recover_the_bound_policyholder(monkeypatch):
    ecw = prebooking_ecw.ecw_backend
    monkeypatch.setattr(ecw, "configured", lambda: True)
    monkeypatch.setattr(ecw, "settings", lambda: ("synthetic-client", "https://ecw.example.invalid"))
    access = AsyncMock(return_value="synthetic-token")
    monkeypatch.setattr(ecw, "_access_token", access)
    monkeypatch.setattr(ecw, "_read", AsyncMock(side_effect=[
        {"id": "child", "resourceType": "Patient", "birthDate": "1980-01-01",
         "name": [{"given": ["Pat"], "family": "Example"}]},
        {"id": "parent", "resourceType": "RelatedPerson", "birthDate": "1950-01-01",
         "patient": {"reference": "Patient/child"},
         "name": [{"given": ["Sam"], "family": "Example"}]},
    ]))
    monkeypatch.setattr(ecw, "_search", AsyncMock(return_value=[
        {"id": "policy", "status": "active", "subscriberId": "MEM123",
         "beneficiary": {"reference": "Patient/child"},
         "subscriber": {"reference": "RelatedPerson/parent"},
         "relationship": {"coding": [{"code": "child"}]},
         "payor": [{"display": "Example Health"}]},
    ]))
    linked = {"id": "clinic-patient", "ecw_patient_id": "child", "given_name": "Pat", "family_name": "Example"}
    rows = [linked]

    def lookup(query, params):
        assert params == ("clinic", "1980-01-01", "mem123")
        assert "i.practice_id = p.practice_id" in query and "p.identity_status = 'confirmed'" in query
        return SimpleNamespace(fetchall=lambda: rows)

    monkeypatch.setattr(prebooking_ecw.staff_store, "_connection",
                        lambda: nullcontext(SimpleNamespace(execute=lookup)))
    values = {"member_id": "MEM123", "birth_date": "1980-01-01"}
    details = asyncio.run(prebooking_ecw.policy("clinic", values, "2026-12-17"))
    assert details["given_name"] == "Pat"
    assert details["relationship"] == "dependent"
    assert details["subscriber_given_name"] == "Sam"
    assert details["source"] == {"_patient_id": "child", "coverage_id": "policy"}
    assert details["service_date"] == "2026-12-17" and details["active_count"] == 1

    rows.append({**linked, "ecw_patient_id": "another-patient"})
    assert asyncio.run(prebooking_ecw.policy("clinic", values, "2026-12-17")) is None
    assert access.await_count == 1


def test_exact_policy_scope_survives_empty_recovery_but_not_conflicting_chart_evidence():
    details = {"member_id": "MEM123", "ecw_multiple_policies": True}
    evidence = {"member_id": "MEM123", "service_date": "2026-12-17", "multiple": True, "active_count": 2,
                "source": {"_patient_id": "synthetic-chart", "coverage_id": "synthetic-primary"}}
    assert prebooking_ecw.update_policy_multiplicity(details, evidence)
    assert details["_prebooking_ecw_policy"] == evidence
    assert not prebooking_ecw.update_policy_multiplicity(details, {})
    assert details["_prebooking_ecw_policy"] == evidence
    assert prebooking_ecw.update_policy_multiplicity(details, {"multiple": True})
    assert "_prebooking_ecw_policy" not in details and details["ecw_multiple_policies"]


def test_bedrock_selects_only_one_available_tool_without_demographics(monkeypatch):
    from app.insurance import prebooking_agent

    sent = []
    calls = []

    def converse(**body):
        sent.append(body)
        return {"stopReason": "tool_use", "output": {"message": {"content": [
            {"toolUse": {"name": "inspect_raw_271", "input": {}}}]}}}

    async def a():
        calls.append("discovery")
        return {"active": True}

    async def b():
        calls.append("alternate")
        return None

    monkeypatch.setattr(prebooking_agent.prebooking_runtime.boto3, "client", lambda *_args, **_kw: SimpleNamespace(converse=converse))
    recovery = prebooking_agent.Recovery()
    result = asyncio.run(recovery.run({"insurance_discovery": a, "inspect_raw_271": b}, {
        "aaa": [{"codes": ["73"], "location": "SUBSCRIBER", "followup": "C"}], "identity_resolved": True}))
    assert result == {"active": True}
    assert calls == ["alternate", "discovery"]
    assert list(recovery.attempts) == ["bedrock", "inspect_raw_271", "insurance_discovery"]
    body = sent[0]
    assert {tool["toolSpec"]["name"] for tool in body["toolConfig"]["tools"]} == {
        "insurance_discovery", "inspect_raw_271"}
    assert "73" in body["messages"][0]["content"][0]["text"]


def test_retained_policy_query_is_scoped_and_recent_identities_expire(monkeypatch):
    import json
    import os
    from uuid import uuid4

    import psycopg
    import pytest
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    from app.core import patient_store, prebooking_identity_store as store
    from app.insurance import prebooking_identity

    url = os.getenv("STAFF_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set STAFF_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "prospective_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    try:
        monkeypatch.setattr(patient_store, "DATABASE_URL", make_conninfo(url, options=f"-csearch_path={schema}"))
        monkeypatch.setattr(patient_store, "_schema_initialized", False)
        monkeypatch.setattr(store, "MAX_CANDIDATES", 12)
        with patient_store._connection() as db:
            store.initialize(db)
            for clinic in ("clinic_a", "clinic_b"):
                raw = {"previsit_raw_object_key": "synthetic", "previsit_raw_sha256": "synthetic",
                       "previsit_context": {
                           "inputs": {"coverage": {"member_id": "ABC-123", "patient_birth_date": "1980-01-01"}},
                           "result": {"insurance_details": {"member_id": "ABC123", "subscriber_birth_date": "1980-01-01"}}},
                       "intake": {"fields": {"member_id": "ABC123", "birth_date": "1980-01-01"}}}
                if clinic == "clinic_b":
                    raw["previsit_context"]["inputs"] = {"coverage": {"member_id": "previous-member", "patient_birth_date": "1980-01-01"}}
                    raw["previsit_context"]["result"]["insurance_details"]["subscriber_birth_date"] = "19800101"
                    raw.pop("intake")
                db.execute("""INSERT INTO insurance_cases (id, practice_id, share_manifest_id,
                    evidence_manifest_id, workflow_json, created_at)
                    VALUES (%s, %s, 'synthetic', 'synthetic', %s, '2026-11-23')""",
                    (clinic, clinic, json.dumps(raw)))
        assert [row["id"] for row in store.historical_responses(["clinic_a"], "abc123", "1980-01-01")] == ["clinic_a"]
        assert [row["id"] for row in store.historical_responses(["clinic_b"], "abc123", "1980-01-01")] == ["clinic_b"]
        assert not store.historical_responses(["clinic_a"], "abc123", "1980-01-02")
        assert not store.historical_responses(["clinic_c"], "abc123", "1980-01-01")
        payer = {"stediId": "SYNTHETIC"}
        details = {"member_id": "ABC123", "birth_date": "1980-01-01"}
        a = prebooking_identity._policy_key("synthetic-secret", "clinic_a", details, payer)
        b = prebooking_identity._policy_key("synthetic-secret", "clinic_b", details, payer)
        assert a != b
        assert a != prebooking_identity._policy_key("synthetic-secret", "clinic_a", details, {"stediId": "OTHER"})
        assert a != prebooking_identity._policy_key("synthetic-secret", "clinic_a",
                                                   {**details, "birth_date": "1980-01-02"}, payer)
        info = {"given_name": "Pat", "family_name": "Example"}
        store.remember_identity("clinic_a", a, "first", info)
        store.remember_identity("clinic_b", b, "second", {"given_name": "Different"})
        assert store.recent_identities([("clinic_a", a)]) == [info]
        assert not store.recent_identities([("clinic_b", a)])
        with patient_store._connection() as db:
            db.execute("UPDATE prebooking_policy_identities SET expires_at = now() WHERE practice_id = 'clinic_a'")
        assert not store.recent_identities([("clinic_a", a)])
    finally:
        with psycopg.connect(url, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_cached_eligibility_identity_is_bound_to_entered_fields_before_ecw_search(monkeypatch):
    from app.insurance import prebooking_identity

    entered = {"member_id": "FIXTURE123", "birth_date": "1980-01-02", "given_name": "", "family_name": ""}
    cached = {"given_name": "Pat", "family_name": "Example", "relationship": "self"}
    monkeypatch.setattr(prebooking_identity, "_recent", lambda *_: [cached])
    monkeypatch.setattr(prebooking_identity, "_history", lambda *_: ([], False))
    monkeypatch.setattr(prebooking_identity, "_intake_names", lambda *_: [])
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "configured", lambda: True)

    async def chart(details, payer, date):
        assert details["birth_date"] == entered["birth_date"]
        assert details["member_id"] == entered["member_id"]
        return {**cached, "member_id": details["member_id"], "source": {"_patient_id": "verified-chart"}}

    monkeypatch.setattr(prebooking_ecw, "_demographic_policy", chart)
    answer = asyncio.run(prebooking_identity.resolve(
        prebooking_identity.network_participation.NMCT_REGISTERED_PRACTICE_ID,
        entered, {"stediId": "60054", "displayName": "Aetna"}, "2026-12-17"))
    assert answer.details == {**cached, "subscriber_birth_date": None}
    assert answer.policy["source"]["_patient_id"] == "verified-chart"


def test_live_medicare_chart_hint_requires_exact_current_policy(monkeypatch):
    from app.insurance import prebooking_live_identity as live

    details = {"member_id": "1AA2DD3CC45", "birth_date": "1980-01-02"}
    payer = {"stediId": "JDNSN", "displayName": "Medicare"}
    source = live.prebooking_ecw_index
    monkeypatch.setattr(live.store, "chart_candidates", lambda *_: ["fixture-chart"])
    monkeypatch.setattr(live.ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(live.ecw_backend, "settings", lambda: ("fixture", "https://fixture.example"))
    monkeypatch.setattr(live.ecw_backend, "_access_token", AsyncMock(return_value="fixture-token"))
    check = AsyncMock(return_value=None)
    monkeypatch.setattr(source, "validate_chart", check)
    monkeypatch.setattr(live, "_demographic_search", AsyncMock(return_value=([], "ecw_demographic_search_unsupported")))
    assert asyncio.run(live.resolve(source.PRACTICE, details, payer, "2026-12-17")) == (
        None, "ecw_demographic_search_unsupported")
    assert check.await_args.args[3:] == ("fixture-chart", details, payer, "2026-12-17")
    check.return_value = {"member_id": details["member_id"], "given_name": "Pat", "family_name": "Example"}
    matched, outcome = asyncio.run(live.resolve(source.PRACTICE, details, payer, "2026-12-17"))
    assert matched == check.return_value and outcome == "identity_verified"


def test_retained_raw_medicare_271_binds_exact_subscriber_when_json_omits_demographics(monkeypatch):
    from app.insurance import prebooking_identity

    payload = {
        "payerId": "JDNSN",
        "x12": ("ST*271*0001~HL*1**20*1~NM1*PR*2*MEDICARE*****PI*JDNSN~"
                "HL*2*1*21*1~HL*3*2*22*0~NM1*IL*1*EXAMPLE*PAT****MI*1AA2DD3CC45~"
                "DMG*D8*19800102~EB*1*IND*30~SE*9*0001~"),
    }
    monkeypatch.setattr(prebooking_identity.object_store, "owns_staff_document", lambda *_: True)
    monkeypatch.setattr(prebooking_identity.object_store, "verified_json", lambda *_: payload)
    row = {"practice_id": "fixture", "id": "fixture", "object_key": "case", "digest": "checksum"}
    details = {"member_id": "1AA2DD3CC45", "birth_date": "1980-01-02"}
    payer = {"stediId": "JDNSN", "displayName": "Medicare"}
    raw, status = prebooking_identity._historical_candidate(row, details, payer)
    assert status == "matched_raw_271"
    assert (raw["given_name"], raw["family_name"]) == ("PAT", "EXAMPLE")
    assert prebooking_identity._historical_candidate(
        row, {**details, "birth_date": "1980-01-03"}, payer)[0] is None
    payload["subscriber"] = {"name": {"person": {"lastName": "CONFLICT"}}}
    assert prebooking_identity._historical_candidate(row, details, payer)[0] is None


@pytest.mark.parametrize("chart_name,chart_relationship,chart_subscriber,expected", [
    ("Pat", "self", "Pat", "matched"),
    ("Other", "self", "Other", "conflict"),
    ("Pat", "dependent", "Other", "conflict"),
])
def test_retained_payer_relationship_reconciles_exact_chart(monkeypatch, chart_name, chart_relationship,
                                                           chart_subscriber, expected):
    from app.insurance import prebooking, prebooking_identity, prebooking_identity_recovery

    details = {"member_id": "SYNTHETIC", "birth_date": "1980-01-01",
               "given_name": "", "family_name": "", "relationship": "self"}
    retained = {"given_name": "Pat", "family_name": "Example", "relationship": "dependent",
                "subscriber_given_name": "Sam", "subscriber_family_name": "Example"}
    chart = {**retained, "given_name": chart_name, "relationship": chart_relationship,
             "subscriber_given_name": chart_subscriber, "subscriber_birth_date": "1980-01-01",
             "member_id": details["member_id"], "source": {"_patient_id": "synthetic"}}
    monkeypatch.setattr(prebooking_identity, "_history", lambda *_: ([], False))
    monkeypatch.setattr(prebooking_identity, "_recent", lambda *_: [retained])
    monkeypatch.setattr(prebooking_identity, "_intake_names", lambda *_: [])
    monkeypatch.setattr(prebooking_ecw, "corroborate", AsyncMock(return_value=chart))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_ecw_index.network_participation,
                        "is_nmct_practice", lambda *_: True)
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_ecw_index, "secret_key", lambda: "synthetic")
    monkeypatch.setattr(prebooking_identity_recovery.ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_ecw_index, "resolve",
                        AsyncMock(return_value=(chart, "identity_verified")))
    monkeypatch.setattr(prebooking_identity_recovery, "exact_ecw_policy", AsyncMock(return_value=(None, "unavailable")))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_diagnostics, "read", lambda: {})
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_agent, "_choose", lambda *_: "search_clinic_identity")

    result = asyncio.run(prebooking_identity_recovery.discover("clinic", details, {"stediId": "EXAMPLE"}, "2026-12-17"))
    assert result.outcome == expected
    if expected == "matched":
        assert result.retained_payer_identity and result.details == retained
        request_details = {**details, **result.details}
        assert not request_details.get("subscriber_birth_date")
        body = prebooking.request_body(request_details, {"stediId": "EXAMPLE"}, {"npi": "1234567893"})
        assert body["subscriber"]["name"]["person"]["firstName"] == "Sam"
        assert body["dependent"]["name"]["person"]["firstName"] == "Pat"
        assert "dateOfBirth" not in body["subscriber"]
        payer_reply = {"subscriber": {**body["subscriber"], "memberId": details["member_id"]}, "dependent": body["dependent"]}
        assert prebooking.matches_identity(payer_reply, request_details)


def test_retained_identity_survives_multiple_chart_policies(monkeypatch):
    from app.insurance import prebooking_identity, prebooking_identity_recovery

    person = {"given_name": "Pat", "family_name": "Example", "relationship": "self"}
    details = {"member_id": "FIXTURE123", "birth_date": "1980-01-01", "given_name": "", "family_name": ""}
    monkeypatch.setattr(prebooking_identity, "_history", lambda *_: ([person], False))
    monkeypatch.setattr(prebooking_identity, "_recent", lambda *_: [])
    monkeypatch.setattr(prebooking_identity, "_intake_names", lambda *_: [])
    monkeypatch.setattr(prebooking_ecw, "corroborate", AsyncMock(return_value={"multiple": True}))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_ecw_index, "secret_key", lambda: None)
    monkeypatch.setattr(prebooking_identity_recovery.ecw_backend, "configured", lambda: False)
    monkeypatch.setattr(prebooking_identity_recovery, "exact_ecw_policy", AsyncMock(return_value=(None, "unavailable")))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_agent, "_choose", lambda *_: "search_clinic_identity")
    result = asyncio.run(prebooking_identity_recovery.discover("clinic", details, {"stediId": "EXAMPLE"}, "2026-12-17"))
    assert result.details == person and result.retained_payer_identity
    assert result.policy == {"multiple": True}


@pytest.mark.parametrize("retained,raw_only,conflicting,expected", [(True, False, False, True), (True, True, False, True), (False, False, False, False), (True, True, True, False)])
def test_rejected_member_can_recover_exact_current_chart_policy(monkeypatch, retained, raw_only, conflicting, expected):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY, NPI, payer_response
    from app.insurance import prebooking_identity, prebooking_agent, prebooking_271

    bound = {"given_name": PERSON["given_name"], "family_name": PERSON["family_name"], "relationship": "self",
             "_retained_payer_labels": ["Archived clinic payer label"]}
    monkeypatch.setattr(prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution(
        "matched", bound, retained_payer_identity=retained)))
    policy = {**bound, "member_id": "CURRENT-MEMBER", "insurer_text": "Archived clinic payer label",
              "source": {"_patient_id": "verified-chart"}, "multiple": True}
    async def chart(_, details, payer, date):
        assert details["member_id"] == PERSON["member_id"] and details["birth_date"] == PERSON["birth_date"]
        assert details["given_name"] == PERSON["given_name"] and payer["stediId"] == PAYER["stediId"] and date == DAY
        assert "Archived clinic payer label" in payer["names"]
        return policy
    chart_read = AsyncMock(side_effect=chart)
    monkeypatch.setattr(prebooking_ecw, "replacement_policy", chart_read)
    fresh = payer_response("30")
    fresh["subscriber"]["memberId"] = policy["member_id"]
    returned = {**fresh, "plans": [], "x12": "synthetic-raw"} if raw_only else fresh
    if conflicting:
        returned["subscriber"]["memberId"] = PERSON["member_id"]
    monkeypatch.setattr(prebooking_271, "recover", lambda *_: None if conflicting else fresh)
    check = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": returned}))
    monkeypatch.setattr(prebooking_recovery, "general_check", check)
    monkeypatch.setattr(prebooking_recovery, "discover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_agent, "_choose", lambda *_: "read_ecw_policy")
    entered = dict(PERSON)
    result = asyncio.run(prebooking_recovery.recover(None, entered, entered, PAYER, {"npi": NPI},
        {"outcome": "complete", "payload": payer_response("30")}, [], practice_id="clinic", rendering_npi=NPI,
        billing_npi=NPI, api_key="synthetic", service_date=DAY, today=DAY, inquiry_date=DAY, origin_ip_chain=None,
        trial_coverage="inactive_today", discovery_used=False, can_read_clinic_identity=False, staff_check=True,
        on_start=lambda: None))
    assert bool(result) is expected
    if expected:
        assert result[0]["member_id"] == policy["member_id"]
        assert result[0]["_recovered_ecw_policy"] == policy
        assert result[0]["ecw_multiple_policies"] is True
        assert check.await_count == 1
    elif conflicting:
        assert entered["_prebooking_payer_identity_conflict"] is True
        assert check.await_count == 2
        assert check.await_args_list[1].args[1]["member_id"] == ""
    else:
        assert chart_read.await_count == 0 and check.await_count == 0


@pytest.mark.parametrize("second_birth, expected", [(None, False), ("1980-01-01", False), ("1980-01-02", True)])
def test_duplicate_self_policy_records_preserve_genuine_subscriber_conflicts(monkeypatch, second_birth, expected):
    patient = {"id": "bound-chart", "birthDate": "1980-01-01", "name": [{"given": ["Pat"], "family": "Example"}]}
    coverage = {"beneficiary": {"reference": "Patient/bound-chart"}, "status": "active",
                "subscriberId": "SYNTHETIC", "class": [{"type": {"coding": [{"code": "plan"}]}, "value": "EXAMPLE"}],
                "relationship": {"coding": [{"code": "self"}]}}
    first = {**coverage, "id": "record-one", "order": 1}
    second = {**coverage, "id": "record-two", "order": 2}
    details = {"given_name": "Pat", "family_name": "Example", "birth_date": patient["birthDate"], "member_id": "SYNTHETIC"}
    result = {**details, "relationship": "self", "subscriber_given_name": "Pat", "subscriber_family_name": "Example",
              "insurer_text": "Example Payer"}
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "_search", AsyncMock(return_value=[first, second]))
    async def record(_client, _issuer, _token, _patient, _details, row, _payer=None):
        return {**result, "subscriber_birth_date": patient["birthDate"] if row is first else second_birth,
                "order": row["order"]}
    monkeypatch.setattr(prebooking_ecw, "_coverage_record", record)
    recovered = asyncio.run(prebooking_ecw._coverage(None, "", "", patient, details, "2026-12-17", {"displayName": "Example Payer"}))
    assert recovered["multiple"] is expected
    if not expected:
        assert recovered["member_id"] == details["member_id"] and recovered["order"] == 1
        assert not recovered.get("other_policies")


def test_ecw_coverage_class_preserves_public_plan_identifier(monkeypatch):
    from app.insurance import prebooking_plan_identity
    patient = {"id": "bound-chart", "resourceType": "Patient", "birthDate": "1980-01-01",
               "name": [{"given": ["Pat"], "family": "Example"}]}
    coverage = {"id": "bound-policy", "subscriber": {"reference": "Patient/bound-chart"},
                "beneficiary": {"reference": "Patient/bound-chart"}, "subscriberId": "SYNTHETIC",
                "relationship": {"coding": [{"code": "self"}]}, "payor": [{"display": "Example Payer"}],
                "class": [{"type": {"coding": [{"code": "plan"}]}, "value": "H9999-001"}]}
    details = {"given_name": "Pat", "family_name": "Example", "birth_date": patient["birthDate"]}
    recovered = asyncio.run(prebooking_ecw._coverage_record(None, "", "", patient, details, coverage))
    assert recovered["plan_classes"][0]["type"] == "plan"
    assert prebooking_plan_identity.from_coverage(recovered)["cms_plan_id"] == "H9999-001"


def test_directory_alias_preserves_reconciled_chart_policy_in_financial_research(monkeypatch):
    patient = {"id": "bound-chart", "resourceType": "Patient", "birthDate": "1980-01-01",
               "name": [{"given": ["Pat"], "family": "Example"}]}
    coverage = {"beneficiary": {"reference": "Patient/bound-chart"}, "status": "active",
                "subscriber": {"reference": "Patient/bound-chart"}, "subscriberId": "SYNTHETIC",
                "relationship": {"coding": [{"code": "self"}]},
                "payor": [{"display": "Humana Health Plan"}],
                "class": [{"type": {"coding": [{"code": "plan"}]}, "value": "PPO"}]}
    rows = [{**coverage, "id": "first", "order": 1}, {**coverage, "id": "duplicate", "order": 2}]
    details = {"given_name": "Pat", "family_name": "Example", "birth_date": patient["birthDate"],
               "member_id": "SYNTHETIC"}
    payer = {"stediId": "UYORK", "primaryPayerId": "61101", "displayName": "Humana",
             "coverageTypes": ["medical"], "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "_search", AsyncMock(return_value=rows))
    initial = asyncio.run(prebooking_ecw._coverage(None, "", "", patient, details, "2026-12-21"))
    assert initial.get("active_count") == 1 and initial.get("multiple") is False
    refreshed = asyncio.run(prebooking_ecw._coverage(None, "", "", patient, details, "2026-12-21", payer))
    assert refreshed.get("active_count") == 1 and refreshed.get("multiple") is False
    assert refreshed["source"] == initial["source"]
    details["ecw_multiple_policies"] = details["deposit_protected"] = True
    assert prebooking_ecw.update_policy_multiplicity(details, refreshed)
    assert details["ecw_multiple_policies"] is details["deposit_protected"] is False
    assert not prebooking_ecw.matches_payer("Humana Health Plan", {**payer, "primaryPayerId": "61103"})
    assert not prebooking_ecw.matches_payer("Humana Healthy Horizons", payer)
    wrong_route = {**payer, "displayName": "Another Medical Payer", "primaryPayerId": "12345"}
    assert asyncio.run(prebooking_ecw._coverage(None, "", "", patient, details, "2026-12-21", wrong_route)) is None
    rows.append({**coverage, "id": "other", "order": 3, "subscriberId": "OTHER-MEMBER",
                 "payor": [{"display": "Another Medical Payer"}]})
    refreshed = asyncio.run(prebooking_ecw._coverage(None, "", "", patient, details, "2026-12-21", payer))
    assert refreshed["multiple"] is True and refreshed["active_count"] == 2
    assert [policy["member_id"] for policy in refreshed["other_policies"]] == ["OTHER-MEMBER"]
    rows[2] = {**coverage, "id": "different-product", "order": 3,
               "class": [{"type": {"coding": [{"code": "plan"}]}, "value": "OTHER-PRODUCT"}]}
    assert asyncio.run(prebooking_ecw._coverage(None, "", "", patient, details, "2026-12-21", payer)) == {"multiple": True}


def test_uncertain_submission_is_not_retried_even_with_retryable_http_status():
    # A transport failure may expose 503 from a proxy after the transaction was submitted.
    reply = {"outcome": "unavailable", "http_status": 503, "submission_state": "uncertain", "payload": {}}
    assert not prebooking_recovery._retryable(reply)
    reply["payload"] = {"errors": [{"code": "42", "followupAction": "Resubmission Allowed"}]}
    assert not prebooking_recovery._retryable(reply)


def test_member_first_recovers_single_bound_raw_subscriber_without_another_paid_request():
    from app.insurance import prebooking
    from testing.test_prebooking_financial_agent import DAY, NPI, PERSON, PAYER, RAW, payer_response
    details = {**PERSON, "given_name": "", "family_name": ""}
    payload = payer_response("30", x12=RAW)
    payload["subscriber"] = {"dateOfBirth": PERSON["birth_date"], "memberId": PERSON["member_id"]}
    gateway = SimpleNamespace(check=AsyncMock(return_value={"outcome": "complete", "payload": payload}))
    result = asyncio.run(prebooking_recovery.check(gateway, details, PAYER,
        {"npi": NPI}, DAY, [], retry=True))
    recovered = prebooking.fill_payer_name(result["payload"], details)
    assert prebooking.matches_identity(result["payload"], recovered)
    assert recovered["given_name"].casefold() == PERSON["given_name"].casefold()
    assert set(result["payload"]["subscriber"]["name"]["person"]) == {"firstName", "lastName"}
    assert prebooking.evaluate(result["payload"], recovered, DAY)["status"] == "active_today"
    gateway.check.assert_awaited_once()


def test_conflicting_structured_and_raw_patient_names_do_not_authorize_collection():
    from app.insurance import prebooking
    from testing.test_prebooking_financial_agent import DAY, NPI, PERSON, PAYER, RAW, payer_response
    details = {**PERSON, "given_name": "", "family_name": ""}
    payload = payer_response("30", x12=RAW.replace("EXAMPLE*PAT", "DIFFERENT*OTHER"))
    gateway = SimpleNamespace(check=AsyncMock(return_value={"outcome": "complete", "payload": payload}))
    reply = asyncio.run(prebooking_recovery.check(gateway, details, PAYER, {"npi": NPI}, DAY, []))
    recovered = prebooking.fill_payer_name(reply["payload"], details)
    assert not prebooking.matches_identity(reply["payload"], recovered)
    assert prebooking.evaluate(reply["payload"], recovered, DAY)["status"] == "needs_review"
    assert prebooking_recovery.failure_kind(reply) == "patient_identity"


def test_completed_nameless_member_reply_can_recover_identity_with_materially_corrected_request(monkeypatch):
    import httpx
    from app.api.routers.staff_flow import staff_prebooking
    from testing.test_prebooking_financial_agent import fixture_app, PERSON, REQUEST, payer_response
    from app.insurance import stedi

    app, _, _ = fixture_app(monkeypatch)
    original = stedi.Client.check
    attempts = []

    async def submit(body):
        attempts.append(body)
        if len(attempts) == 1:
            payload = payer_response("30")
            payload["subscriber"].pop("name")
            return {"outcome": "complete", "payload": payload}
        return await original(body)

    lookup = AsyncMock(return_value=staff_prebooking.prebooking_identity.Resolution("matched", {**PERSON, "relationship": "self"}))
    monkeypatch.setattr(staff_prebooking.prebooking_identity_recovery, "discover", lookup)
    monkeypatch.setattr(stedi.Client, "check", AsyncMock(side_effect=submit))

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/api/staff/prebooking-estimate/check", json=REQUEST)

    reply = asyncio.run(run())
    assert reply.status_code == 200
    result = reply.json()
    assert result["coverage"]["status"] == "active_today" and result["collection"]["amount_cents"] == 500
    assert len(attempts) == 3 and "name" not in attempts[0]["subscriber"]
    assert attempts[1]["subscriber"]["name"]["person"]["firstName"] == PERSON["given_name"]
    lookup.assert_awaited_once()


def test_raw_aaa_do_not_resubmit_overrides_permission_in_structured_error():
    from testing.test_prebooking_financial_agent import DAY, NPI, PERSON, PAYER, RAW
    body = {"errors": [{"code": "42", "location": "SUBSCRIBER_BENEFITS", "followupAction": "Resubmission Allowed"}],
            "x12": RAW.replace("SE*", "AAA*N**42*N~SE*")}
    gateway = SimpleNamespace(check=AsyncMock(return_value={"outcome": "payer_error", "payload": body}))
    reply = asyncio.run(prebooking_recovery.check(gateway, PERSON, PAYER, {"npi": NPI}, DAY, [], retry=True))
    gateway.check.assert_awaited_once()
    assert not prebooking_recovery._retryable(reply)


@pytest.mark.parametrize("code,location", [("79", "PAYER"), ("15", "SUBSCRIBER"), ("33", "SUBSCRIBER")])
def test_correctable_nameless_rejection_recovers_identity_then_discovers_policy(monkeypatch, code, location):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY, NPI, payer_response
    from app.insurance import prebooking_identity, prebooking_identity_recovery, prebooking_agent

    entered = {**PERSON, "given_name": "", "family_name": "", "relationship": "self"}
    rejected = {"outcome": "payer_error", "payload": {"errors": [
        {"code": code, "location": location, "followupAction": "C"}]}}
    resolved = AsyncMock(return_value=prebooking_identity.Resolution("matched", {**PERSON, "relationship": "self"}))
    monkeypatch.setattr(prebooking_identity_recovery, "discover", resolved)
    monkeypatch.setattr(prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution("missing")))
    monkeypatch.setattr(prebooking_recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_recovery.stedi_payers, "search_payer", AsyncMock(return_value=PAYER))
    alternate = {**PAYER, "stediId": "ALTERNATE"}
    async def discover(details, *_, **__):
        assert details["given_name"] == PERSON["given_name"]
        assert details["family_name"] == PERSON["family_name"]
        return {**details, "member_id": "CORRECTED"}, alternate
    discovery = AsyncMock(side_effect=discover)
    monkeypatch.setattr(prebooking_recovery, "discover", discovery)
    verified = payer_response("30")
    verified.update(payerId="ALTERNATE")
    verified["subscriber"]["memberId"] = "CORRECTED"
    checks = AsyncMock(side_effect=[({"npi": NPI}, rejected), ({"npi": NPI}, {"outcome": "complete", "payload": verified})])
    monkeypatch.setattr(prebooking_recovery, "general_check", checks)
    monkeypatch.setattr(prebooking_agent, "_choose", lambda names, _: "search_clinic_identity" if "search_clinic_identity" in names else names[0])
    result = asyncio.run(prebooking_recovery.recover(None, entered, dict(entered), PAYER, {"npi": NPI}, rejected, [],
        practice_id="clinic", rendering_npi=NPI, billing_npi=NPI, api_key="synthetic", service_date=DAY,
        today=DAY, inquiry_date=DAY, origin_ip_chain=None, trial_coverage="payer_rejected", discovery_used=False,
        can_read_clinic_identity=True, staff_check=True, on_start=lambda: None))
    assert resolved.await_count == 1
    assert discovery.await_count == 1 and checks.await_count == 2
    assert result and result[0]["member_id"] == "CORRECTED" and result[1]["stediId"] == "ALTERNATE"
    assert entered["given_name"] == PERSON["given_name"]


def test_correctable_route_rejection_verifies_directory_without_unchanged_retry(monkeypatch):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY, NPI
    from app.insurance import prebooking_identity, prebooking_identity_recovery, prebooking_agent

    entered = {**PERSON, "given_name": "", "family_name": "", "relationship": "self"}
    rejected = {"outcome": "payer_error", "payload": {"errors": [
        {"code": "79", "location": "PAYER", "followupAction": "C"}]}}
    resolution = AsyncMock(return_value=prebooking_identity.Resolution("missing"))
    monkeypatch.setattr(prebooking_identity_recovery, "discover", resolution)
    monkeypatch.setattr(prebooking_identity, "resolve", resolution)
    monkeypatch.setattr(prebooking_recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    directory = AsyncMock(return_value=PAYER)
    monkeypatch.setattr(prebooking_recovery.stedi_payers, "search_payer", directory)
    checks = AsyncMock()
    monkeypatch.setattr(prebooking_recovery, "general_check", checks)
    discovery = AsyncMock()
    monkeypatch.setattr(prebooking_recovery, "discover", discovery)
    monkeypatch.setattr(prebooking_agent, "_choose", lambda names, _: names[0])
    result = asyncio.run(prebooking_recovery.recover(None, entered, dict(entered), PAYER, {"npi": NPI}, rejected, [],
        practice_id="clinic", rendering_npi=NPI, billing_npi=NPI, api_key="synthetic", service_date=DAY,
        today=DAY, inquiry_date=DAY, origin_ip_chain=None, trial_coverage="payer_rejected", discovery_used=False,
        can_read_clinic_identity=True, staff_check=True, on_start=lambda: None))
    assert result is None
    assert directory.await_count == 1
    assert entered["_prebooking_route_recovery_outcome"] == "verified"
    assert entered["_prebooking_identity_recovery_outcome"] == "missing"
    assert checks.await_count == discovery.await_count == 0


def test_correctable_commercial_recovery_can_use_exact_live_ecw_policy(monkeypatch):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY
    from app.insurance import prebooking_identity, prebooking_identity_recovery as recovery

    entered = {**PERSON, "given_name": "", "family_name": "", "relationship": "self"}
    expected = {**PERSON, "relationship": "self", "source": {"_patient_id": "bound-chart"}}
    monkeypatch.setattr(recovery.prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution("missing")))
    monkeypatch.setattr(recovery.ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(recovery.prebooking_ecw_index, "secret_key", lambda: None)
    monkeypatch.setattr(recovery, "exact_ecw_policy", AsyncMock(return_value=(None, "ecw_member_search_not_advertised")))
    monkeypatch.setattr(recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(recovery.prebooking_card_evidence, "recover_stored", AsyncMock(return_value=(None, "card_match_missing")))
    monkeypatch.setattr(recovery.prebooking_diagnostics, "read", lambda: {})
    live = AsyncMock(return_value=(expected, "identity_verified"))
    monkeypatch.setattr(recovery.prebooking_live_identity, "resolve", live)
    monkeypatch.setattr(recovery.prebooking_agent, "_choose", lambda names, _: names[0])
    result = asyncio.run(recovery.discover("clinic", entered, PAYER, DAY, allow_demographic_fallback=True))
    assert live.await_count == 1 and result.outcome == "matched"
    assert result.details["given_name"] == PERSON["given_name"] and result.policy == expected


def test_correctable_provider_required_data_uses_only_verified_context_tin(monkeypatch):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY, NPI, payer_response
    from app.insurance import prebooking_agent, prebooking_identity

    rejected = {"outcome": "payer_error", "payload": {"errors": [
        {"code": "15", "location": "PROVIDER", "followupAction": "C"}]}}
    monkeypatch.setattr(prebooking_recovery.stedi_payers, "search_payer", AsyncMock(return_value=PAYER))
    monkeypatch.setattr(prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution("missing")))
    monkeypatch.setattr(prebooking_recovery, "discover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_agent, "_choose", lambda names, _: names[0])
    client = SimpleNamespace(check=AsyncMock(return_value={"outcome": "complete", "payload": payer_response("30")}))
    result = asyncio.run(prebooking_recovery.recover(client, dict(PERSON), dict(PERSON), PAYER, {"npi": NPI}, rejected, [],
        practice_id="clinic", rendering_npi=NPI, billing_npi=NPI, api_key="synthetic", service_date=DAY,
        today=DAY, inquiry_date=DAY, origin_ip_chain=None, trial_coverage="payer_rejected", discovery_used=False,
        can_read_clinic_identity=True, staff_check=True, on_start=lambda: None,
        provider_context={"rendering_npi": NPI, "tin": "000000001"}))
    assert result and client.check.await_count == 1
    assert client.check.await_args.args[0]["provider"] == {"npi": NPI, "tin": "000000001"}


def test_discovery_replacement_requires_payer_and_provider_bound_confirmation(monkeypatch):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY, NPI, payer_response
    from app.insurance import prebooking_identity, prebooking_agent

    neutral = {"outcome": "payer_error", "payload": {"errors": [
        {"code": "75", "location": "SUBSCRIBER", "followupAction": "C"}]}}
    alternate = {**PAYER, "stediId": "NEW-PAYER"}
    entered = dict(PERSON)
    monkeypatch.setattr(prebooking_recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution("missing")))
    monkeypatch.setattr(prebooking_recovery, "discover", AsyncMock(return_value=(PERSON, alternate)))
    monkeypatch.setattr(prebooking_agent, "_choose", lambda names, _: names[0])
    # A patient-bound active 271 on the old route cannot verify the newly discovered policy.
    check = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": payer_response("30")}))
    monkeypatch.setattr(prebooking_recovery, "general_check", check)
    result = asyncio.run(prebooking_recovery.recover(None, entered, dict(PERSON), PAYER, {"npi": NPI}, neutral, [],
        practice_id="clinic", rendering_npi=NPI, billing_npi=NPI, api_key="synthetic", service_date=DAY,
        today=DAY, inquiry_date=DAY, origin_ip_chain=None, trial_coverage="payer_rejected", discovery_used=False,
        can_read_clinic_identity=False, staff_check=True, on_start=lambda: None))
    assert result is None and check.await_count == 1
    assert entered["_prebooking_discovery_recovery_outcome"] == "candidate"


def test_named_correctable_route_research_never_resubmits_only_a_directory_alias(monkeypatch):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY, NPI
    from app.insurance import prebooking_identity, prebooking_identity_recovery, prebooking_agent

    rejected = {"outcome": "payer_error", "payload": {"errors": [
        {"code": "79", "location": "PAYER", "followupAction": "C"}]}}
    entered = {**PERSON, "relationship": "self"}
    canonical = {**PAYER, "stediId": "CANONICAL", "primaryPayerId": PAYER["stediId"]}
    resolution = AsyncMock(return_value=prebooking_identity.Resolution("matched", dict(entered)))
    monkeypatch.setattr(prebooking_identity_recovery, "discover", resolution)
    monkeypatch.setattr(prebooking_recovery.stedi_payers, "search_payer", AsyncMock(return_value=canonical))
    # Even if discovery returned the canonical ID for the same policy, a second
    # paid eligibility call would have the identical effective request scope.
    monkeypatch.setattr(prebooking_recovery, "discover", AsyncMock(return_value=(dict(entered), canonical)))
    monkeypatch.setattr(prebooking_agent, "_choose", lambda names, _: names[0])
    check = AsyncMock()
    monkeypatch.setattr(prebooking_recovery, "general_check", check)
    result = asyncio.run(prebooking_recovery.recover(None, entered, dict(entered), PAYER, {"npi": NPI}, rejected, [],
        practice_id="clinic", rendering_npi=NPI, billing_npi=NPI, api_key="synthetic", service_date=DAY,
        today=DAY, inquiry_date=DAY, origin_ip_chain=None, trial_coverage="payer_rejected", discovery_used=False,
        can_read_clinic_identity=True, staff_check=True, on_start=lambda: None))
    assert result is None and check.await_count == 0
    assert entered["_prebooking_route_recovery_outcome"] == "verified"
    assert entered["_prebooking_identity_recovery_outcome"] == "matched"
    assert resolution.await_count == 1 and resolution.await_args.kwargs["allow_demographic_fallback"]


def test_chart_locators_use_bounded_independent_exact_queries(monkeypatch):
    """A combined historical UNION can time out before returning a known chart."""
    from contextlib import contextmanager
    from app.core import patient_store, prebooking_identity_store as store
    from psycopg.errors import QueryCanceled

    queries = []
    class Database:
        def execute(self, query, params=()):
            if "SET LOCAL" in query:
                return self
            if "UNION ALL" in query:
                raise QueryCanceled("combined chart candidate scan exceeded its deadline")
            queries.append((query, params))
            self.rows = ([{"chart": "clinic-chart"}] if "staff_patients" in query else
                         [{"chart": "clinic-chart"}, {"chart": "historical-chart"}] if len(queries) == 2 else [])
            return self
        def fetchall(self):
            return self.rows
    @contextmanager
    def connection():
        yield Database()

    monkeypatch.setattr(patient_store, "_connection", connection)
    assert store.chart_candidates(["practice"], "Example-123", "1980-01-01", 5) == ["clinic-chart", "historical-chart"]
    assert len(queries) == 5
    assert all(params[-1] == 5 for _, params in queries)


def test_correctable_commercial_stored_card_can_finish_document_read(monkeypatch):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY
    from app.insurance import prebooking_identity, prebooking_identity_recovery as recovery

    entered = {**PERSON, "given_name": "", "family_name": "", "relationship": "self"}
    found = {"given_name": PERSON["given_name"], "family_name": PERSON["family_name"], "relationship": "self"}
    monkeypatch.setattr(recovery.prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution("missing")))
    monkeypatch.setattr(recovery.ecw_backend, "configured", lambda: False)
    monkeypatch.setattr(recovery.prebooking_ecw_index, "secret_key", lambda: None)
    monkeypatch.setattr(recovery, "exact_ecw_policy", AsyncMock(return_value=(None, "ecw_member_search_not_advertised")))
    monkeypatch.setattr(recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(recovery.prebooking_card_evidence, "recover_stored", AsyncMock(return_value=(found, "identity_verified")))
    monkeypatch.setattr(recovery.prebooking_agent, "_choose", lambda names, _: names[0])
    bounded_wait = asyncio.wait_for

    async def simulate_document_latency(operation, timeout):
        if operation.__qualname__.endswith("cards.<locals>.read") and timeout < 35:
            operation.close()
            raise TimeoutError
        return await bounded_wait(operation, timeout)

    monkeypatch.setattr(recovery.asyncio, "wait_for", simulate_document_latency)
    result = asyncio.run(recovery.discover("clinic", entered, PAYER, DAY, allow_demographic_fallback=True))
    assert result.outcome == "matched"
    assert result.details == found


def test_same_payer_manager_identity_can_correct_nameless_rejection(monkeypatch):
    from testing.test_prebooking_financial_agent import PERSON, PAYER, DAY, NPI, payer_response
    from app.insurance import prebooking_identity, prebooking_identity_recovery, prebooking_agent

    entered = {**PERSON, "given_name": "", "family_name": "", "relationship": "self"}
    rejected = {"outcome": "complete", "payload": {"errors": [
        {"code": "73", "location": "SUBSCRIBER", "followupAction": "C"}]}}
    monkeypatch.setattr(prebooking_identity_recovery, "discover", AsyncMock(return_value=prebooking_identity.Resolution("missing")))
    monkeypatch.setattr(prebooking_recovery.prebooking_patient_route, "retained", AsyncMock(return_value=None))
    manager = AsyncMock(return_value=({**entered, **PERSON, "relationship": "self"}, PAYER))
    monkeypatch.setattr(prebooking_recovery.prebooking_patient_route, "recent_receipts", manager)
    monkeypatch.setattr(prebooking_recovery, "discover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_agent, "_choose", lambda names, _: names[0])
    checks = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": payer_response("30")}))
    monkeypatch.setattr(prebooking_recovery, "general_check", checks)
    client = SimpleNamespace(settings=SimpleNamespace(mode="production"), transport=None)
    result = asyncio.run(prebooking_recovery.recover(client, entered, dict(entered), PAYER, {"npi": NPI}, rejected, [],
        practice_id="clinic", rendering_npi=NPI, billing_npi=NPI, api_key="synthetic", service_date=DAY,
        today=DAY, inquiry_date=DAY, origin_ip_chain=None, trial_coverage="payer_rejected", discovery_used=False,
        can_read_clinic_identity=True, staff_check=True, on_start=lambda: None))
    assert result and result[1] == PAYER and result[0]["given_name"] == PERSON["given_name"]
    manager.assert_awaited_once()
    checks.assert_awaited_once()
    assert checks.call_args.args[1]["family_name"] == PERSON["family_name"]


@pytest.mark.parametrize('transposition', [True, False])
def test_aaa71_returns_specific_birth_date_correction_with_no_identity_disclosure(monkeypatch, transposition):
    from testing.test_prebooking_financial_agent import fixture_app, REQUEST, PAYER, payer_response
    from app.insurance import stedi

    app, _, _ = fixture_app(monkeypatch)
    rejected = payer_response('30')
    rejected['subscriber'].pop('name')
    rejected['errors'] = [{'code': '71', 'location': 'SUBSCRIBER', 'followupAction': 'C'}]
    rejected.pop('plans')
    check = AsyncMock(return_value={'outcome': 'complete', 'payload': rejected})
    monkeypatch.setattr(stedi.Client, 'check', check)
    async def recovery(client, details, *_args, **_kwargs):
        if transposition:
            details['_prebooking_birth_date_correction'] = 'month_day_swap_verified'
        return None
    monkeypatch.setattr(prebooking_recovery, 'recover', recovery)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
            return await client.post('/api/staff/prebooking-estimate/check', json=REQUEST)
    answer = asyncio.run(run())
    assert answer.status_code == 200
    result = answer.json()
    assert result['recovery_reason'] == 'birth_date_mismatch'
    assert result['eligibility_recovery']['birth_date'] == ('month_day_swap_verified' if transposition else 'confirmation_required')
    assert result['patient_given_name'] == '' and result['patient_family_name'] == ''
    assert not result.get('offer_patient_card') and not result.get('card_recovery')
    assert result['collection']['basis'] == 'eligibility_unresolved' and result['patient_min_cents'] is None
    check.assert_awaited_once()


@pytest.mark.parametrize("orders,can_select", [((1, 2), True), ((2, 1), True), ((1, 1), False),
                                               ((None, 2), False), ((2, 3), False)])
def test_inactive_replacement_uses_only_an_explicit_chart_primary(monkeypatch, orders, can_select):
    from app.insurance import prebooking_ecw

    rows = [{"id": str(i), "status": "active", "beneficiary": {"reference": "Patient/example"},
             "order": order} for i, order in enumerate(orders)]
    monkeypatch.setattr(prebooking_ecw.ecw_backend, "_search", AsyncMock(return_value=rows))
    async def read(*args):
        row = args[-1]
        return {"order": row["order"], "member_id": row["id"], "insurer_text": "Example",
                "source": {"coverage_id": row["id"]}}
    monkeypatch.setattr(prebooking_ecw, "_coverage_record", read)
    result = asyncio.run(prebooking_ecw._coverage(None, "", "", {"id": "example"},
        {"_replace_inactive_policy": True, "member_id": ""}, "2026-12-27"))
    if can_select:
        assert result["order"] == 1 and result["multiple"] is True
        assert result["other_policies"][0]["order"] == 2
    else:
        assert result == {"multiple": True}
