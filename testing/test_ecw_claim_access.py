import asyncio
from urllib.parse import parse_qs

import httpx
import pytest

from app.insurance import ecw_backend as backend
from app.insurance.ecw import ecw_claims

DAY = "2026-12-31"
CHART = {"_patient_id": "p1"}


def resource(name, *operations):
    return {"type": name, "interaction": [{"code": code} for code in operations]}


@pytest.mark.parametrize("mode,expected", [
    ("no_visit", "claim_reference_unavailable"), ("charge_only", "claim_reference_unavailable"),
    ("denied", "claim_scope_denied"), ("wrong_patient", "no_claim_identifiers"),
    ("linked", "claim_identifiers_found"), ("search", "claim_identifiers_found"),
])
def test_claim_access_is_scoped_to_supported_operations(monkeypatch, mode, expected):
    monkeypatch.setattr(backend, "settings", lambda: ("example", "https://issuer.test/fhir"))
    monkeypatch.setattr(backend.ecw, "_client_assertion", lambda *_: "assertion")
    requests = []
    claim = resource("Claim", "read")
    if mode == "search":
        claim = {**resource("Claim", "search-type"), "searchParam": [{"name": "patient"}]}
    statement = {"rest": [{"resource": [claim, resource("ChargeItem", "search-type"), resource("Encounter", "search-type")],
        "security": {"extension": [{"url": "oauth-uris", "extension": [{"url": "token", "valueUri": "https://issuer.test/token"}]}]}}]}
    visit = {"id": "e1", "status": "finished", "subject": {"reference": "Patient/p1"}, "period": {"start": "2026-01-01"}}
    charge = {"resourceType": "ChargeItem", "status": "billable", "subject": {"reference": "Patient/p1"},
              "context": {"reference": "Encounter/e1"}, "code": {"coding": [{"code": "95724"}]}}
    if mode != "charge_only":
        charge["supportingInformation"] = [{"reference": "Claim/c1"}]
    row = {"id": "c1", "resourceType": "Claim", "status": "active", "use": "claim",
           "patient": {"reference": "Patient/p2" if mode == "wrong_patient" else "Patient/p1"},
           "identifier": [{"value": "claim-1"}]}

    def bundle(rows):
        return httpx.Response(200, json={"resourceType": "Bundle", "entry": [{"resource": item} for item in rows]})

    def handler(request):
        path = request.url.path
        requests.append(path)
        if path == "/fhir/metadata":
            return httpx.Response(200, json=statement)
        if path == "/token":
            scope = parse_qs(request.content.decode())["scope"][0]
            assert scope in {"system/Encounter.read system/ChargeItem.read", "system/Claim.r", "system/Claim.rs"}
            if scope == "system/Claim.r" and mode == "denied":
                return httpx.Response(400, json={"error": "invalid_scope"})
            return httpx.Response(200, json={"access_token": "test", "scope": scope})
        if path == "/fhir/Encounter":
            return bundle([] if mode == "no_visit" else [visit, {**visit, "id": "e2", "subject": {"reference": "Patient/p2"}}])
        if path == "/fhir/ChargeItem":
            assert dict(request.url.params) == {"subject": "p1", "context": "e1"}
            return bundle([charge, {**charge, "context": {"reference": "Encounter/e2"}, "supportingInformation": [{"reference": "Claim/c2"}]}])
        if path == "/fhir/Claim":
            assert mode == "search" and dict(request.url.params) == {"patient": "p1"}
            return bundle([row])
        assert path == "/fhir/Claim/c1" and mode in {"linked", "wrong_patient"}
        return httpx.Response(200, json=row)

    review = {}
    status, ids = asyncio.run(ecw_claims.claim_search(backend, CHART, day=DAY, codes={"95724"},
                                                    review=review, transport=httpx.MockTransport(handler)))
    assert status == expected
    assert ids == (["claim-1"] if mode in {"linked", "search"} else [])
    assert review["historical_charge_codes"] == ([] if mode == "no_visit" else ["95724"])
    assert requests.count("/fhir/metadata") == 1


def test_diagnostic_research_is_not_limited_to_bluecard():
    from app.insurance.prebooking_document_recovery import DocumentRecovery
    from app.insurance.prebooking_financial_tools import rate_research_menu
    from types import SimpleNamespace

    docs = DocumentRecovery("practice", {"displayName": "Example"}, {}, DAY)
    lines = [{"id": "office", "code": "99204"}, {"id": "test", "code": "95724"}]
    gaps = {"deductible"}
    docs.configure_rates(gaps, {"place_of_service": "11"}, lines, {}, {}, None, "in_network")
    menu = rate_research_menu(docs.actions(), gaps, SimpleNamespace(scopes=set()), docs.revision, None, None)
    assert set(menu) == {"read_historical_claim_evidence"}
    assert docs.claim_scope[3] == [lines[1]]
