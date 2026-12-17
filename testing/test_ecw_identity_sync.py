import asyncio
import os
from datetime import date
from uuid import uuid4
from unittest.mock import AsyncMock

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.api.services import ecw_identity_sync
from app.core import ecw_identity_index, patient_store
from app.insurance import ecw_backend, prebooking_ecw, prebooking_ecw_index, prebooking_identity, prebooking_identity_recovery


@pytest.fixture
def postgres_index(monkeypatch):
    url = os.getenv("STAFF_TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set STAFF_TEST_DATABASE_URL to a disposable PostgreSQL database")
    schema = "identity_sync_" + uuid4().hex
    with psycopg.connect(url, autocommit=True) as db:
        db.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
    monkeypatch.setattr(patient_store, "DATABASE_URL", make_conninfo(url, options=f"-csearch_path={schema}"))
    monkeypatch.setattr(patient_store, "_schema_initialized", False)
    try:
        yield
    finally:
        with psycopg.connect(url, autocommit=True) as db:
            db.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_encounter_sync_resolves_unregistered_chart_and_replaces_policy(monkeypatch, postgres_index):
    index = prebooking_ecw_index
    chart = "unregistered-chart"
    secret = "test-secret"
    dob = "1960-01-02"
    today = date(2026, 12, 17)
    payer = {"stediId": "JDNSN", "displayName": "Medicare"}
    member = "FIXTURE123"
    rows = [{"resourceType": "Coverage", "id": "policy", "status": "active", "subscriberId": member,
             "beneficiary": {"reference": f"Patient/{chart}"}}]
    monkeypatch.setenv("COMMERCIAL_EVIDENCE_HMAC_KEY", secret)
    monkeypatch.setattr(ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(ecw_backend, "settings", lambda: ("client", "https://fixture.example"))
    monkeypatch.setattr(ecw_backend, "practice_appointment_date", AsyncMock(return_value=[{"patient_id": chart}]))
    monkeypatch.setattr(ecw_backend, "_access_token", AsyncMock(return_value="test-token"))
    patient = {"resourceType": "Patient", "id": chart, "birthDate": dob,
               "name": [{"given": ["Pat"], "family": "Fixture"}]}
    monkeypatch.setattr(ecw_backend, "_read", AsyncMock(return_value=patient))
    search = AsyncMock(side_effect=lambda *a: rows)
    monkeypatch.setattr(ecw_backend, "_search", search)
    monkeypatch.setattr(prebooking_ecw, "_coverage_record", AsyncMock(side_effect=lambda *a: {
        "member_id": a[5]["subscriberId"], "given_name": "Pat", "family_name": "Fixture",
        "relationship": "self", "source": {"_patient_id": chart, "coverage_id": "policy"}}))
    monkeypatch.setattr(prebooking_identity, "resolve", AsyncMock(return_value=prebooking_identity.Resolution("missing")))

    async def run():
        await ecw_identity_sync.sync_once(today, secret)
        initial = index.key(secret, member, dob)
        assert ecw_identity_index.candidates(index.PRACTICE, initial, 3) == [chart]
        assert ecw_identity_index.candidates("another-practice", initial, 3) == []
        details = {"member_id": member, "birth_date": dob, "given_name": "", "family_name": ""}
        resolution = await prebooking_identity_recovery.discover(index.PRACTICE, details, payer, today.isoformat())
        assert resolution.outcome == "matched"
        assert resolution.policy["source"]["_patient_id"] == chart
        assert (await index.resolve(index.PRACTICE, {**details, "birth_date": "1960-01-03"}, payer,
                                    today.isoformat()))[1] == "ecw_identity_index_no_match"

        rows[0]["subscriberId"] = "NEW123"
        assert (await index.resolve(index.PRACTICE, details, payer, today.isoformat()))[1] == "ecw_identity_index_stale"
        search.side_effect = ecw_backend.EcwBackendError("Source temporarily unavailable")
        await ecw_identity_sync.refresh([chart], secret)
        assert ecw_identity_index.candidates(index.PRACTICE, initial, 3) == [chart]
        search.side_effect = lambda *a: rows
        await ecw_identity_sync.refresh([chart], secret)
        assert ecw_identity_index.candidates(index.PRACTICE, initial, 3) == []
        assert ecw_identity_index.candidates(index.PRACTICE, index.key(secret, "NEW123", dob), 3) == [chart]

    monkeypatch.setattr(prebooking_identity_recovery, "exact_ecw_policy",
                        AsyncMock(return_value=(None, "ecw_member_search_not_advertised")))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_card_evidence, "recover", AsyncMock(return_value=None))
    monkeypatch.setattr(prebooking_identity_recovery.prebooking_card_evidence, "recover_stored",
                        AsyncMock(return_value=(None, "card_match_missing")))
    asyncio.run(run())


def test_ecw_locator_rejects_multiple_live_chart_matches(monkeypatch):
    index = prebooking_ecw_index
    monkeypatch.setenv("COMMERCIAL_EVIDENCE_HMAC_KEY", "test-secret")
    monkeypatch.setattr(ecw_backend, "configured", lambda: True)
    monkeypatch.setattr(ecw_backend, "settings", lambda: ("client", "https://fixture.example"))
    monkeypatch.setattr(ecw_backend, "_access_token", AsyncMock(return_value="test-token"))
    monkeypatch.setattr(ecw_identity_index, "candidates", lambda *a: ["first", "second"])
    monkeypatch.setattr(index, "validate_chart", AsyncMock(return_value={"member_id": "EXACT-MEMBER"}))
    assert asyncio.run(index.resolve(index.PRACTICE, {"member_id": "EXACT-MEMBER", "birth_date": "1960-01-02"},
                                    {"stediId": "CMS"}, "2026-12-17")) == (None, "identity_conflict")
