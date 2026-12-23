"""Check that pre-booking gives an upfront instruction independently of insured liability."""

import pytest

from app.insurance import prebooking_cash


@pytest.mark.parametrize('method,expected_cents,decision', [
    (None, 0, 'deferred'), ('percentage_reference_floor', 0, 'deferred'), ('diagnostic_day_copay', 5000, 'partial'),
])
def test_signed_blue_cross_policy_keeps_reference_and_only_collects_supported_copay(monkeypatch, method,
                                                                                    expected_cents, decision):
    from app.insurance import network_participation, prebooking_collection, prebooking_reference_pricing
    from testing.synthetic_policy import ADVANCE_POLICY

    code = '95886' if method == 'diagnostic_day_copay' else '99214'
    lines = [{'id': 'line', 'code': code, 'units': 1}]
    estimated_fee = [{'code': code, 'units': 1, 'amount_cents': 11156, 'basis': 'bcbstx_rate_fallback', 'source': 'library:fixture'}]
    monkeypatch.setattr(prebooking_reference_pricing, 'references', lambda *_: (estimated_fee, True))
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: ADVANCE_POLICY)
    collection = {'amount_cents': None, 'basis': 'needs_review'}
    if method:
        collection['_evidence_advance'] = {'amount_cents': 5000, 'method': method, 'evidence_ids': ['plans[0].benefits.coPayment[0]']}
    result = prebooking_cash.finalize({'coverage': {'status': 'active_today'}, 'collection': collection,
        'network_status': 'in_network', 'network_evidence': {'source': 'clinic_library_contract'},
        'patient_registration': True, 'place_of_service': '11', 'financial_gaps': ['cost_sharing']},
        network_participation.NMCT_PRACTICE_ID, {'stediId': '84980', 'displayName': 'Blue Cross and Blue Shield of Texas'},
        '2026-12-18', lines)
    assert result['collection']['amount_cents'] == expected_cents
    assert result['collection']['decision'] == decision
    assert result['collection']['estimated_patient_responsibility_cents'] is None
    assert result['pricing_reference_lines'] == estimated_fee
    assert not result.get('deposit_lines')


@pytest.mark.parametrize("reason", [
    "identity_not_found",
    "identity_conflict",
    "identity_source_unavailable",
    "provider_configuration",
    "provider_access",
    "payer_route",
    "payer_unsupported",
    "payer_rejected",
    "uncertain_submission",
    "visit_date",
])
def test_incomplete_eligibility_has_explicit_collection_hold(reason):
    payload = prebooking_cash.finalize({"coverage": {"status": "needs_review"},
        "patient_given_name": "", "patient_family_name": "", "recovery_reason": reason,
        "collection": {"amount_cents": None, "reason": "Evidence is incomplete."}},
        "primary", {"stediId": "JDNSN", "displayName": "Medicare"}, "2026-12-17", [])
    assert payload["collection"]["amount_cents"] == 0
    assert payload["collection"]["basis"] == "eligibility_unresolved"
    assert payload["collection"]["decision"] == "hold"
    assert "responsibility is unknown" in payload["collection"]["reason"]
    assert payload["collection"]["estimated_patient_responsibility_cents"] is None
    assert payload["eligibility_verification"] == "unverified"
    assert payload["financial_gaps"] == [reason]


@pytest.mark.parametrize("first,last,expected", [("", "", "first and last name"), ("Example", "", "last name"), ("", "Patient", "first name")])
def test_medicare_missing_identity_asks_only_for_missing_names(first, last, expected):
    from app.insurance import prebooking_unavailable
    result = prebooking_unavailable.result("primary", {"member_id": "1AA1AA1AA11", "birth_date": "1970-01-01",
        "given_name": first, "family_name": last, "offer_patient_card": True},
        {"stediId": "JDNSN", "displayName": "Medicare of Texas"}, "2026-12-21", [],
        "Beneficiary identity missing before eligibility.", recovery_reason="identity_not_found")
    assert result["check_ids"] == [] and result["eligibility_verification"] == "unverified"
    assert result["collection"]["decision"] == "hold" and result["collection"]["estimated_patient_responsibility_cents"] is None
    assert expected in result["patient_question"] and "A card upload is optional" in result["patient_question"]
    assert result["required_patient_identity_fields"] == [key for key, name in (("given_name", first), ("family_name", last)) if not name]
    assert result["next_steps"] == [{"why": "identity_not_found", "action": result["patient_question"],
                                     "value_to_check": "Missing patient or insurance information for the existing check"}]


@pytest.mark.parametrize("payer,member,first,last,reason", [
    ("JDNSN", "1AA1AA1AA11", "Example", "Patient", "identity_not_found"),
    ("JDNSN", "", "", "", "identity_not_found"),
    ("JDNSN", "1AA1AA1AA11", "", "", "provider_access"),
    ("EXAMPLE", "SYNTHETIC", "", "", "provider_access"),
])
def test_inapplicable_name_dependency_does_not_request_prominent_name_fields(payer, member, first, last, reason):
    from app.insurance import prebooking_unavailable

    result = prebooking_unavailable.result("primary", {"member_id": member, "birth_date": "1970-01-01",
        "given_name": first, "family_name": last, "offer_patient_card": True},
        {"stediId": payer, "displayName": "Example Insurer"}, "2026-12-21", [],
        "Eligibility remains unverified.", recovery_reason=reason)
    assert not result.get("required_patient_identity_fields")


@pytest.mark.parametrize("scenario,expected",
    [("approved_commercial_deposit", (18800, "refundable_clinic_deposit", "deposit")),
     ("verified_commercial_share", (7900, "anticipated_services", "insured")),
     ("family_remaining_copay", (2500, "office_copay", "partial")),
     ("medicare_protected", (0, "qmb_protection", "protected")),
     ("medicaid_protected", (0, "payer_cost_share_protected", "protected")),
     ("secondary_unresolved", (0, "clinic_claim_deferral", "deferred")),
     ("authorization_unresolved", (0, "clinic_claim_deferral", "deferred")),
     ("out_of_network_without_allowance", (0, "clinic_claim_deferral", "deferred")),
     ("commercial_missing_rate_and_reference", (0, "clinic_claim_deferral", "deferred")),
     ("uncertain_background_execution", (0, "clinic_claim_deferral", "deferred"))])
def test_patient_bound_collection_policy_uses_independent_evidence(monkeypatch, scenario, expected):
    from app.insurance import prebooking_reference_pricing

    calls = []
    number = None
    basis = "needs_review"
    scoped = {"network_status": "in_network", "network_evidence": {"source": "payer_participation_message"},
              "patient_registration": {"member_id": "FIXTURE"}, "patient_given_name": "Pat",
              "patient_family_name": "Fixture", "financial_gaps": ["cost_sharing"],
              "coverage": {"status": "active_today"}, "place_of_service": "11"}
    if scenario == "verified_commercial_share":
        number, basis = 7900, "anticipated_services"
        scoped.update(estimate_status="priced", patient_min_cents=7900, patient_max_cents=7900)
    elif scenario == "family_remaining_copay":
        number, basis = 2500, "office_copay"
    elif scenario == "medicare_protected":
        scoped["qmb_protected"] = True
    elif scenario == "medicaid_protected":
        scoped["cost_share_protected"] = True
    elif scenario == "secondary_unresolved":
        scoped["financial_gaps"] = ["secondary_coverage"]
    elif scenario == "authorization_unresolved":
        scoped["collection_blocker"] = "Prior authorization still applies."
    elif scenario == "out_of_network_without_allowance":
        scoped["network_status"] = "out_of_network"
    elif scenario == "uncertain_background_execution":
        scoped["_financial_recovery"] = {"uncertain_submission": True}

    def references(result, practice_id, date, lines):
        calls.append(("price_references", lines[0]["code"], date))
        if scenario == "commercial_missing_rate_and_reference":
            return [], False
        return [{"code": "99204", "units": 1, "amount_cents": 18800,
                 "basis": "bcbstx_rate_fallback", "source": "Approved synthetic reference"}], True

    monkeypatch.setattr(prebooking_cash.prebooking_collection, "configured_policy",
                        lambda *_: {"mode": "collect_supported_advance"})
    monkeypatch.setattr(prebooking_reference_pricing, "references", references)
    answer = prebooking_cash.finalize({**scoped, "collection": {"amount_cents": number,
        "basis": basis, "reason": "Bound benefit or identified evidence gap."}},
        "primary", {"stediId": "SYNTHETIC-COMMERCIAL", "displayName": "Example Commercial"}, "2026-12-17",
        [{"id": "office", "code": "99204", "units": 1}])
    assert tuple(answer["collection"][field] for field in ("amount_cents", "basis", "decision")) == expected
    assert answer["collection"]["estimated_patient_responsibility_cents"] == (7900 if scenario == "verified_commercial_share" else None)
    if number is None and scenario not in {"medicare_protected", "medicaid_protected"}:
        assert calls == [("price_references", "99204", "2026-12-17")]
    else:
        assert calls == []
    if scenario == "approved_commercial_deposit":
        assert answer["deposit_lines"][0]["basis"] == "bcbstx_rate_fallback"


def test_reference_hierarchy_keeps_scoped_rates_and_modifiers(monkeypatch):
    from app.api.routers import commercial_estimator as _api  # Initialize the normal commercial facade first.
    from app.api.routers.commercial_flow import commercial_previsit_rate_reference as blue
    from app.insurance import prebooking_reference_pricing as pricing

    actions = []
    selected = [{"id": name, "code": code, "units": units, "modifiers": modifiers}
                for name, code, units, modifiers in [
                    ("contract", "99204", 1, []), ("blue", "95907", 2, []),
                    ("medicare", "93880", 1, []), ("word", "95886", 3, ["26"])]]

    def blue_reference(result, *_):
        actions.append("bcbstx")
        assert [line["id"] for line in result["codes"]] == ["blue", "medicare", "word"]
        result["temporary_rate_reference"] = {"reference_place_of_service": "11", "lines": [
            {"id": "blue", "units": 2, "unit_reference_cents": 11000, "source_reference": "library:bcbs"}]}

    def medicare_fee(code, modifiers, day, pos):
        actions.append(("medicare", code, tuple(modifiers)))
        assert pos == "11" and day == "2026-12-17"
        return {"allowed_cents": 10000, "source_reference": "Approved CMS reference"} if code == "93880" else None

    def cash_quote(practice, date, lines, **scope):
        actions.append("word")
        assert [line["id"] for line in lines] == ["word"] and scope == {"include_items": True, "reference": True}
        return {"source": "Clinic Word prices", "items": [{"code": "95886", "units": 3, "amount_cents": 6000}]}

    monkeypatch.setattr(blue, "_attach_temporary_blue_cross_rates", blue_reference)
    monkeypatch.setattr(pricing.medicare_fees, "benchmark", medicare_fee)
    monkeypatch.setattr(pricing.prebooking_cash, "quote", cash_quote)
    quotes, complete = pricing.references({"payer": "Aetna", "place_of_service": "11", "_pricing_scope": {
        "inputs": {"place_of_service": "11"}, "source": {}, "priced_rows": {"contract": {
            "allowed_basis": "prior_contract_reference", "allowed_cents": 13895,
            "rate_resolution": {"status": "RESOLVED"}, "rate_source": "Approved fee revision"}}}},
        "primary", "2026-12-17", selected)
    assert complete and sum(row["amount_cents"] for row in quotes) == 51895
    assert [row["basis"] for row in quotes] == [
        "prior_contract_reference", "bcbstx_rate_fallback", "medicare_fee_benchmark", "clinic_cash_schedule"]
    assert actions == ["bcbstx", ("medicare", "93880", ()), ("medicare", "95886", ("26",)), "word"]


def test_agent_revisits_read_tool_after_new_evidence_without_repeating_same_revision():
    import asyncio
    from app.insurance import prebooking_agent

    recovery = prebooking_agent.Recovery(max_actions=5)
    actions = []

    async def raw():
        actions.append("raw")
    async def coverage():
        actions.append("new_coverage")
    async def run():
        await recovery.run(lambda: {"read_raw": raw, "get_coverage": coverage},
            {"gap": "accumulator"}, revision=lambda tool: str("new_coverage" in actions) if tool == "read_raw" else "")
    asyncio.run(run())
    assert actions == ["raw", "new_coverage", "raw"]
    assert recovery.stop_reason == "no_available_tools"


def test_conflicting_annual_limit_does_not_block_a_verified_remaining_balance():
    from app.insurance.prebooking_collection import operational_blocker

    general = {"oop_annual_conflict_ids": ["two-annual-rows"]}
    applicable = {"oop_annual_conflict_ids": ["two-annual-rows"], "oop_remaining_cents": 8500}
    assert operational_blocker(general, {"lines": [{"benefits": applicable}]}) is None
    assert operational_blocker(general, {"lines": [{
        "benefits": {**applicable, "oop_remaining_conflict_ids": ["two-remaining-rows"]}}]})
    assert operational_blocker(general, {"lines": [{"benefits": general}]})


def test_agent_continues_after_source_timeout_and_recalculates():
    import asyncio
    from app.insurance import prebooking_agent, prebooking_runtime

    calls = []
    recovered = {}

    async def timed_out():
        calls.append("clinic_source_timeout")
        raise asyncio.TimeoutError

    async def alternative():
        calls.append("payer_evidence")
        recovered.update(amount_cents=1780, basis="office_copay")

    async def run():
        token = prebooking_runtime.current.set(prebooking_runtime.Execution({}))
        try:
            recovery = prebooking_agent.Recovery(stage="financial_evidence", max_actions=3)
            await recovery.run({"first_source": timed_out, "alternate_source": alternative},
                {"cause": "missing_copay"}, stop=lambda: "benefits_reconciled" if recovered else None)
            assert recovery.attempts == {"first_source": "source_deadline", "alternate_source": "no_usable_result"}
            assert recovery.stop_reason == "benefits_reconciled"
        finally:
            prebooking_runtime.current.reset(token)
    # A deterministic native tool selection response keeps the fixture independent of AWS.
    from unittest.mock import patch
    with patch.object(prebooking_runtime.Execution, "select", return_value=(None, None)):
        asyncio.run(run())
    assert calls == ["clinic_source_timeout", "payer_evidence"]
    assert recovered == {"amount_cents": 1780, "basis": "office_copay"}


def test_plan_discovery_retries_transient_read_failure_and_reconciles_virtual_cost_share():
    import asyncio
    import httpx
    from app.insurance import prebooking_agent

    calls = []
    recovered = {}

    async def discover():
        calls.append("plan_document")
        if len(calls) == 1:
            raise httpx.ReadTimeout("unavailable")
        recovered.update(amount_cents=0, deductible_applies=False)

    recovery = prebooking_agent.Recovery(stage="financial_evidence", max_actions=4)
    asyncio.run(recovery.run({"discover_plan_identity": discover}, {"gap": "deductible"},
                            stop=lambda: "benefits_reconciled" if recovered else None))
    assert calls == ["plan_document", "plan_document"]
    assert recovered == {"amount_cents": 0, "deductible_applies": False}
    assert recovery.stop_reason == "benefits_reconciled"


def test_source_http_error_retry_is_bounded_and_excludes_paid_and_denied_requests():
    import asyncio
    import httpx
    from app.insurance import prebooking_agent

    for tool, status, expected in (("discover_plan_identity", 503, 2),
                                   ("discover_plan_identity", 403, 1),
                                   ("targeted_service_inquiry", 503, 1)):
        calls = []

        async def unavailable():
            calls.append(tool)
            request = httpx.Request("GET", "https://example.invalid")
            raise httpx.HTTPStatusError("unavailable", request=request,
                                        response=httpx.Response(status, request=request))

        recovery = prebooking_agent.Recovery(stage="financial_evidence", max_actions=4)
        asyncio.run(recovery.run({tool: unavailable}, {"gap": "deductible"}))
        assert len(calls) == expected
        assert recovery.stop_reason == "no_available_tools"


def test_wellcare_texas_medical_evidence_gap_returns_verified_provider_contact():
    from app.insurance import network_participation, prebooking_knowledge

    payer = {"stediId": "EGASA", "primaryPayerId": "14163", "displayName": "Wellcare Medicare"}
    payload = prebooking_cash.finalize({"coverage": {"status": "needs_review"}, "payer": payer["displayName"],
        "patient_given_name": "Pat", "patient_family_name": "Example", "recovery_reason": "payer_identity_conflict",
        "collection": {"amount_cents": None, "reason": "No matched medical evidence."}},
        network_participation.NMCT_PRACTICE_ID, payer, "2026-12-18", [{"code": "95908", "units": 1}])
    assert payload["collection"]["amount_cents"] == 0
    assert payload["collection"]["decision"] == "hold"
    assert payload["collection"]["estimated_patient_responsibility_cents"] is None
    assert payload["payer_call"]["phone"] == "1-855-538-0454"
    assert payload["payer_call"]["source"] == prebooking_knowledge.SOURCES["wellcare_tx_medicare_provider"]
    assert "current member ID" in payload["payer_call"]["questions"][0]
    assert "active medical product" in payload["payer_call"]["questions"][1]


def test_rejected_verified_route_escalates_to_stedi_after_electronic_recovery():
    from app.insurance import prebooking

    payer = {"stediId": "QDTRP", "displayName": "Blue Cross and Blue Shield of Texas"}
    coverage = prebooking.evaluate({"errors": [{"code": "79", "followupAction": "Please Correct and Resubmit", "location": "PAYER"}]}, {}, "2026-12-20")
    result = prebooking_cash.finalize({"coverage": coverage, "recovery_reason": "payer_route",
        "eligibility_recovery": {"route": "verified", "provider": "configured_no_enrollment_required", "identity": "missing"},
        "check_ids": ["ec_synthetic-79"], "offer_patient_card": True,
        "collection": {"amount_cents": None, "basis": "needs_review", "reason": coverage["message"]}},
        "primary", payer, "2026-12-20", [{"code": "99213", "units": 1}])
    assert result["collection"]["amount_cents"] == 0
    assert result["collection"]["decision"] == "hold"
    assert "clinic administrator" not in result["collection"]["reason"]
    assert result["payer_call"] is None
    support = next(step for step in result["next_steps"] if step["why"] == "clearinghouse_dependency")
    assert "support@stedi.com" in support["action"]
    assert "ec_synthetic-79" in support["value_to_check"]
    assert any(step["why"] == "patient_identity" for step in result["next_steps"])


def test_conditional_reference_is_not_complete_patient_liability(monkeypatch):
    from app.api.routers.patient_prebooking import _patient_view
    from app.insurance import prebooking_reference_pricing
    monkeypatch.setattr(prebooking_reference_pricing, 'references', lambda *_: ([], False))
    planned = {'coverage': {'status': 'active_today'}, 'network_status': 'in_network',
               'estimate_status': 'conditional', 'patient_min_cents': 12345, 'patient_max_cents': 12345,
               'financial_gaps': ['clinic_rate'], 'collection': {'amount_cents': None, 'reason': 'Await applicable allowance.'}}
    result = prebooking_cash.finalize(planned, 'primary', {'stediId': '84980', 'displayName': 'Blue Cross and Blue Shield of Texas'},
                                      '2026-12-21', [])
    assert result['collection']['decision'] == 'deferred'
    assert result['collection']['amount_cents'] == 0
    assert result['collection']['estimated_patient_responsibility_cents'] is None
    assert _patient_view(result, 'Example')['conditional_patient_share_cents'] == 12345
    assert result['patient_min_cents'] == result['patient_max_cents'] == 12345


def test_patient_view_preserves_conditional_range_and_separate_arrival_amount():
    from app.api.routers.patient_prebooking import _patient_view
    result = {'estimate_status': 'conditional', 'patient_min_cents': 2000, 'patient_max_cents': 10000,
              'collection': {'decision': 'deposit', 'amount_cents': 2000, 'estimated_patient_responsibility_cents': None}}
    view = _patient_view(result, 'Example')
    assert view['amount_cents'] == 2000
    assert view['conditional_patient_share_range_cents'] == (2000, 10000)
    assert view['estimated_patient_responsibility_cents'] is None


@pytest.mark.parametrize('gap', ['billing_protection', 'secondary_coverage', 'service_coverage'])
def test_pending_protection_or_coverage_keeps_modeled_share_separate_from_complete_liability(gap):
    result = prebooking_cash.finalize({'coverage': {'status': 'active_today'}, 'network_status': 'in_network',
        'estimate_status': 'priced', 'patient_min_cents': 30499, 'patient_max_cents': 30499,
        'financial_gaps': [gap], 'collection': {'amount_cents': None, 'reason': 'Await verified protection or coverage.'}},
        'primary', {'stediId': 'EXAMPLE'}, '2026-12-21', [])
    assert result['collection']['amount_cents'] == 0
    assert result['collection']['decision'] == 'deferred'
    assert result['collection']['estimated_patient_responsibility_cents'] is None
    assert result['estimate_status'] == 'conditional'
    assert result['patient_min_cents'] == result['patient_max_cents'] == 30499


def test_commercial_missing_identity_requests_name_without_card():
    from app.insurance import prebooking_unavailable
    result = prebooking_unavailable.result('primary', {'member_id': 'EXAMPLE', 'birth_date': '1970-01-01',
        'given_name': '', 'family_name': '', 'offer_patient_card': True},
        {'stediId': 'EXAMPLE', 'displayName': 'Example Insurer'}, '2026-12-30', [],
        'The payer rejected the inquiry.', recovery_reason='patient_identity')
    assert result['required_patient_identity_fields'] == ['given_name', 'family_name']
    assert 'A card upload is optional' in result['patient_question']
    assert result['collection']['estimated_patient_responsibility_cents'] is None
