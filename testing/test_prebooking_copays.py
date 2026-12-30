"""Staff copay labels and arrival decisions use the same selected benefit."""
import pytest

from app.insurance import network_participation, prebooking_collection
from test_collection_guidance import scenario
from testing.synthetic_policy import COPAY_POLICY
from app.insurance.stedi_benefits.normalize import normalize_stedi_271


@pytest.mark.parametrize("payer_id", ["60054", "84980", "87726", "61101", "62308"])
def test_specialist_office_copay_outranks_generic_same_schedule(payer_id):
    base = {"service": {"system": "STC", "value": "98"}, "coverageLevel": "IND",
            "network": {"indicator": "Y"}, "placesOfService": [{"code": "11"}]}
    generic = dict(base, amount="30", messages=["Office Visit"])
    specialist = dict(base, amount="60", messages=["Specialist Office Visit"])

    def normalize(rows, specialties):
        payload = {"payerId": payer_id, "plans": [{"name": "Commercial PPO", "benefits": {
            "statuses": [dict(base, status="ACTIVE_COVERAGE")], "coPayment": rows}}]}
        return normalize_stedi_271(payload, "98", True, procedure_code="99204", office_visit=True,
            service_date="2026-12-15", place_of_service="11", provider_specialties=specialties)

    for rows in ([generic, specialist], [specialist, generic]):
        terms = normalize(rows, ["Neurology"])
        assert terms["copay_cents"] == 6000
        assert prebooking_collection._terms(terms, "99204")["copay_scope"] == "specialist"
        assert len(terms["reported_options"]) == 2
        assert normalize(rows, [])["copay_cents"] is None
    assert normalize([generic, specialist, dict(specialist, amount="70")], ["Neurology"])["copay_cents"] is None
    assert normalize([generic, dict(specialist, network={"indicator": "N"})], ["Neurology"])["copay_cents"] == 3000
    assert normalize([generic, dict(specialist, messages=["Specialist Office Visit, after deductible"])],
                     ["Neurology"])["copay_cents"] is None


def office_case():
    case = scenario(1500)
    match = {"status": "matched", "binding": "synthetic-binding", "match_version": 2}
    benefits = case["benefits"]
    benefits.update(identity=match, service_date_matches=True, oop_remaining_cents=330000)
    price = case["price_range"]
    price.update(complete=False, patient_min_cents=None, patient_max_cents=None)
    line = price["lines"][0]
    line.update(allowed_cents=12000, allowed_basis="clinic_contract", calculation=None)
    line["benefits"].update(active=True, network_status="in_network", service_coverage_confirmed=True,
        service_date_matches=True, copay_cents=1500, coinsurance_percent="0",
        oop_remaining_cents=330000, copay_period="VISIT", copay_id="selected",
        reported_options=[{"id": "selected", "kind": "copay", "service_type_code": "98",
            "amount_cents": 1500, "network": "IN_NETWORK", "time_period": "VISIT",
            "coverage_level": "INDIVIDUAL", "payer_note": "PHYSICIAN OFFICE VISIT SPECIALIST"}])
    return match, benefits, price, [{"id": "office", "code": "99203", "units": 1}]


@pytest.mark.parametrize("note,code,scope", [
    ("PHY VISIT - SPECIALIST", "99203", "specialist"),
    ("Office Visit", "99203", "office"),
    ("Specialist AND PCP", "99203", "office"),
    ("PRIMARY CARE PROVIDER", "99203", "primary_care"),
    ("DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL; OFFICE VISIT - PROFESSIONAL", "95907", "diagnostic"),
    ("DIAGNOSTIC MEDICAL PROCEDURE - PROFESSIONAL; OFFICE VISIT - PROFESSIONAL", "99203", "office"),
    ("", "99203", None),
])
def test_label_follows_selected_row_only(note, code, scope):
    terms = office_case()[2]["lines"][0]["benefits"]
    row = terms["reported_options"][0]
    row["payer_note"] = note
    terms["reported_options"].append({**row, "id": "other", "payer_note": "Specialist"})
    assert prebooking_collection._terms(terms, code).get("copay_scope") == scope
    row["amount_cents"] += 1
    assert prebooking_collection._terms(terms, code).get("copay_scope") is None


@pytest.mark.parametrize("balance,expected", [(330000, 1500), (500, 1500), (0, None)])
def test_active_commercial_policies_use_one_full_copay(monkeypatch, balance, expected):
    match, benefits, price, services = office_case()
    benefits.update(has_secondary=True, verified_commercial_secondary=True, oop_remaining_cents=balance)
    price["lines"][0]["benefits"]["oop_remaining_cents"] = balance
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: COPAY_POLICY)
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, match, price, services, {'source': 'clinic_library_contract'}, False, place_of_service='11', service_date='2026-12-27')
    assert result["amount_cents"] == expected
    if expected:
        assert prebooking_collection.operational_blocker(benefits, price, result) is None


@pytest.mark.parametrize("balance,expected", [(8000, 8000), (7999, None)])
def test_diagnostic_copay_uses_the_copay_not_the_total_fee_as_cap_threshold(balance, expected):
    from app.insurance import prebooking_scenarios
    from test_prebooking_scenarios import diagnostic_estimate

    result, rows = diagnostic_estimate()
    for row in rows:
        row["benefits"].update(oop_balance_scope="individual", oop_remaining_cents=balance)
    prebooking_scenarios.project_conditional_range(result)
    assert result["patient_max_cents"] == expected


@pytest.mark.parametrize("flag", ["qmb_status", "coverage_status_conflict", "source_errors",
                                  "verified_commercial_secondary", "original_medicare", "network_conflict"])
def test_other_coverage_never_overrides_protection_or_unverified_policy(monkeypatch, flag):
    match, benefits, price, services = office_case()
    benefits.update(has_secondary=True, verified_commercial_secondary=True)
    benefits[flag] = False if flag == "verified_commercial_secondary" else "protected"
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: COPAY_POLICY)
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, match, price, services, {'source': 'clinic_library_contract'}, False,
        place_of_service='11', service_date='2026-12-27')
    assert result["amount_cents"] is None


def test_fixed_copay_is_the_arrival_amount_even_with_additional_coinsurance(monkeypatch):
    match, benefits, price, services = office_case()
    benefits["plan_details"] = {"names": ["Commercial PPO"]}
    price["lines"][0]["benefits"].update(coinsurance_percent="20", cost_share="cumulative",
                                        deductible_applies=False, copay_period="VISIT")
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: COPAY_POLICY)
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, match, price, services, {'source': 'clinic_library_contract'}, False,
        place_of_service='11', service_date='2026-12-27')
    assert result["amount_cents"] == 1500
    assert result["basis"] == "office_copay"


@pytest.mark.parametrize("reason,expected", [("EMG 4 Areas", 130000), ("EMG", 0), ("EMG 4 Areas and Botox", 0)])
def test_cash_package_requires_explicit_four_area_booking(monkeypatch, reason, expected):
    from app.insurance import prebooking_unavailable, prebooking_cash
    config = {"id": "test", "filename": "Cash", "effective_from": "2026-01-01",
              "rows": [{"code": "PACKAGE", "label": "Comprehensive Full Study - Arms & Legs",
                        "price_kind": "named_package", "cash_cents": 130000}]}
    monkeypatch.setattr(prebooking_cash.practice_prices, "current", lambda *_: config)
    details = {"given_name": "", "family_name": "", "member_id": "", "birth_date": "1980-01-01",
               "reason": reason, "payment_preference": "self_pay"}
    selected = [{"code": "95907", "units": 1, "id": "study"}, {"code": "95886", "units": 1, "id": "needle"}]
    result = prebooking_unavailable.result(network_participation.NMCT_PRACTICE_ID, details,
        {"displayName": "Self pay", "stediId": ""}, "2026-12-27", selected, planning_provisional=True)
    assert result["collection"]["amount_cents"] == expected
    if expected:
        assert result["collection"]["decision"] == "self_pay"
        assert sum(item["amount_cents"] for item in result["self_pay_items"]) == expected


@pytest.mark.parametrize("status,day,policy,expected", [
    ("not_qmb", "2026-12-27", {}, 1500),
    ("qmb", "2026-12-27", {}, 0),
    ("not_qmb", "2026-12-26", {}, None),
    ("not_qmb", "2026-12-27", {**COPAY_POLICY, "mode": "defer_to_claim"}, 0),
])
def test_medicare_specialist_advance_requires_bound_clearance(monkeypatch, status, day, policy, expected):
    match, benefits, price, services = office_case()
    benefits["plan_details"] = {"names": ["Medicare Advantage PPO"], "medicare_ppo_evidence": True}
    price.update(complete=True, patient_min_cents=1500, patient_max_cents=1500)
    terms = price["lines"][0]["benefits"]
    terms.update(cost_share="copay", deductible_applies=False, requires_review=True,
                 review_reasons=["Confirm the plan's referral requirement and, if required, that a referral is on file."],
                 published_plan_rule={"office_specialist_copay_cents": 1500, "url": "https://example.test",
                                      "effective_from": "2026-01-01", "effective_to": "2026-12-31"})
    terms["reported_options"][0]["time_period"] = ""
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: policy)
    result = prebooking_collection._prospective_collection(
        network_participation.NMCT_PRACTICE_ID, "EXAMPLE", benefits, match, price, services,
        {"source": "clinic_library_contract"}, True, place_of_service="11", service_date="2026-12-27",
        billing_protection={"status": status, "identity_binding": match["binding"], "service_date": day,
                            "reference": "test", "verified_at": "2026-12-27T00:00:00Z"},
        review={"payments": {"amount_cents": 200, "reference": "payment"}})
    assert result["amount_cents"] == expected


def test_expired_secondary_does_not_suppress_primary_copay(monkeypatch):
    match, benefits, price, services = office_case()
    benefits.update(has_secondary=False, resolved_secondary="inactive_secondary", plan_details={"names": ["Commercial PPO"]})
    price["lines"][0]["benefits"].update(cost_share="cumulative", deductible_applies=False)
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: COPAY_POLICY)
    result = prebooking_collection._prospective_collection(
        network_participation.NMCT_PRACTICE_ID, "EXAMPLE", benefits, match, price, services,
        {"source": "clinic_library_contract"}, False, place_of_service="11", service_date="2026-12-27")
    assert result["amount_cents"] == 1500


@pytest.mark.parametrize("cap,expected", [(330000, 1500), (900, 1500)])
def test_visit_copay_precedes_additional_coinsurance(monkeypatch, cap, expected):
    match, benefits, price, services = office_case()
    benefits["plan_details"] = {"names": ["Commercial PPO"]}
    price["lines"][0]["benefits"].update(coinsurance_percent="20", cost_share="payer_returned",
                                        deductible_applies=False, oop_remaining_cents=cap)
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: {})
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, match, price, services, {'source': 'clinic_library_contract'}, False,
        place_of_service='11', service_date='2026-12-27', review={"payments": {"amount_cents": 200, "reference": "paid"}})
    assert result["amount_cents"] == expected
    assert result["basis"] == "office_copay"


@pytest.mark.parametrize("basis,expected", [("prior_contract_reference", 1500), ("clinic_contract", 1500)])
def test_planning_reference_does_not_override_stedi_copay(monkeypatch, basis, expected):
    match, benefits, price, services = office_case()
    benefits["plan_details"] = {"names": ["Commercial PPO"]}
    line = price["lines"][0]
    line.update(allowed_cents=900, allowed_basis=basis)
    terms = line["benefits"]
    terms.update(copay_period="", cost_share="copay", deductible_applies=False)
    terms["reported_options"][0]["time_period"] = ""
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: {})
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, match, price, services, {'source': 'clinic_library_contract'}, False,
        place_of_service='11', service_date='2026-12-27')
    assert result["amount_cents"] == expected


@pytest.mark.parametrize('family_cap,expected', [(5000, 1500), (None, None)])
def test_fixed_copay_when_either_household_cap_covers_it(monkeypatch, family_cap, expected):
    match, benefits, price, services = office_case()
    benefits["plan_details"] = {"names": ["Commercial PPO"]}
    terms = price["lines"][0]["benefits"]
    terms.update(cost_share="copay", deductible_applies=False, oop_balance_scope="family_rule_unverified",
                 oop_remaining_cents=None, accumulator_evidence={"oop": {"in_network": {
                     "individual": {"remaining_cents": 2500}, "family": {"remaining_cents": family_cap}}}})
    monkeypatch.setattr(prebooking_collection, 'configured_policy', lambda *_: {})
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        'EXAMPLE', benefits, match, price, services, {'source': 'clinic_library_contract'}, False,
        place_of_service='11', service_date='2026-12-27')
    assert result["amount_cents"] == expected
    assert terms["oop_remaining_cents"] is None


@pytest.mark.parametrize("status,echo,remaining,expected", [
    ("not_qmb", None, 100000, 1500), ("not_qmb", False, 100000, None),
    ("not_qmb", None, 0, None), ("unconfirmed", None, 100000, None),
    ("qmb", None, 100000, None),
])
def test_specialist_copay_with_dated_hets_protection(monkeypatch, status, echo, remaining, expected):
    match, benefits, price, services = office_case()
    benefits.update(plan_details={"names": ["Medicare Advantage PPO"]}, service_date_matches=echo,
                    oop_remaining_cents=remaining, coverage_evidence={"status": "ACTIVE", "start": "2026-01-01"})
    terms = price["lines"][0]["benefits"]
    terms.update(service_date_matches=echo, oop_remaining_cents=remaining, copay_period="DAY")
    terms["reported_options"][0].update(service_type_code="BY", network="IN_AND_OUT_OF_NETWORK", time_period="DAY")
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: {})
    result = prebooking_collection._prospective_collection(
        network_participation.NMCT_PRACTICE_ID, "EXAMPLE", benefits, match, price, services,
        {"source": "clinic_library_contract"}, False, place_of_service="11", service_date="2026-12-27",
        billing_protection={"status": status, "identity_binding": match["binding"], "service_date": "2026-12-27",
                            "reference": "test", "verified_at": "2026-12-27T00:00:00Z"})
    assert result["amount_cents"] == expected


@pytest.mark.parametrize("payer_id", ["60054", "84980", "87726", "61101", "62308"])
@pytest.mark.parametrize("status,expected", [(None, 4000), ("pending", 4000), ("denied", None), ("expired", None)])
def test_referral_is_a_scheduling_requirement_for_supported_copays(monkeypatch, payer_id, status, expected):
    from app.insurance import prebooking_booking

    match, benefits, price, services = office_case()
    benefits["plan_details"] = {"names": ["Commercial HMO"]}
    row = price["lines"][0]
    terms = row["benefits"]
    terms.update(copay_cents=4000, oop_remaining_cents=435544, referral_signal="required",
                 authorization_signal="not_required", requirements={"referral": {"required": "required", "status": status}})
    terms["reported_options"][0].update(amount_cents=4000, payer_note="PHYSICIAN OFFICE VISIT")
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: COPAY_POLICY)
    result = prebooking_collection._prospective_collection(network_participation.NMCT_PRACTICE_ID,
        payer_id, benefits, match, price, services, {"source": "clinic_library_contract"}, False,
        place_of_service="11", service_date="2026-12-27")
    blocker = prebooking_collection.operational_blocker(benefits, price, result)
    assert (None if blocker else result["amount_cents"]) == expected
    reasons = prebooking_booking._service_checks(services, {"priced_rows": {"office": row}}, "in_network")
    assert any("referral" in reason for reason in reasons)
    if expected:
        assert result["basis"] == "office_copay"
        terms["reported_options"][0]["payer_note"] = "Office visit only with referral"
        assert prebooking_collection.operational_blocker(benefits, price, result)
        terms["reported_options"][0]["payer_note"] = "PHYSICIAN OFFICE VISIT"
        terms["authorization_signal"] = "required"
        assert prebooking_collection.operational_blocker(benefits, price, result)
        terms.update(authorization_signal="not_required", oop_remaining_cents=0)
        assert prebooking_collection.operational_blocker(benefits, price, result)


@pytest.mark.parametrize("product,payer,protection,change,expected", [
    ("Medicare Advantage PPO", "61101", "not_qmb", {}, 1500),
    ("Medicare Advantage PPO", "CUSTOM", "not_qmb", {}, 1500),
    ("Employer PPO", "CUSTOM", None, {}, 1500),
    ("Medicare Advantage PPO", "CUSTOM", "qmb", {}, None),
    ("Medicare Advantage PPO", "CUSTOM", "unknown", {}, None),
    ("Medicare Advantage PPO", "CUSTOM", "not_qmb", {"service_date_matches": False}, None),
    ("Employer PPO", "CUSTOM", None, {"oop_remaining_cents": 0}, None),
    ("Employer PPO", "CUSTOM", None, {"copay_remaining_cents": 0}, None),
    ("Employer PPO", "CUSTOM", None, {"oop_annual_cents": 0}, None),
    ("Employer PPO", "CUSTOM", None, {"oop_annual_conflict_ids": ["one", "two"]}, None),
    ("Employer PPO", "CUSTOM", None, {"oop_remaining_conflict_ids": ["one", "two"]}, None),
    ("Employer PPO", "CUSTOM", None, {"oop_balance_scope": "family_rule_unverified"}, None),
    ("Employer PPO", "CUSTOM", None, {"accumulator_evidence": {"oop": {
        "in_network": {"family": {"remaining_cents": 0}}}}}, None),
    ("Employer PPO", "CUSTOM", None, {"copay_conflict_ids": ["one", "two"]}, None),
    ("Employer PPO", "CUSTOM", None, {"authorization_signal": "required"}, None),
    ("Employer PPO", "CUSTOM", None, {"qmb_status": "protected"}, None),
    ("Employer PPO", "CUSTOM", None, {"coinsurance_percent": "20"}, None),
    ("Employer PPO", "CUSTOM", None, {"deductible_applies": True}, None),
    ("Employer PPO", "CUSTOM", None, {"service_coverage_confirmed": False}, None),
    ("Employer PPO", "CUSTOM", None, {"excluded_service_evidence_ids": ["telehealth"]}, 1500),
    ("Employer PPO", "CUSTOM", None, {"excluded_service_evidence_ids": ["selected"]}, None),
    ("Employer PPO", "CUSTOM", None, {"excluded_service_evidence_ids": ["excluded"],
                                      "selected_benefit_ids": ["selected", "excluded"]}, None),
    ("Employer PPO", "87726", None, {}, None),
    ("Employer PPO", "62308", None, {}, None),
    ("Employer PPO", "84980", None, {}, None),
])
def test_fixed_visit_copay_with_unreported_oop(monkeypatch, product, payer, protection, change, expected):
    match, benefits, price, services = office_case()
    benefits.update(plan_details={"names": [product]}, oop_remaining_cents=None,
                    coverage_evidence={"status": "ACTIVE", "start": "2026-01-01"})
    terms = price["lines"][0]["benefits"]
    terms.update(oop_remaining_cents=None, oop_annual_cents=395000, deductible_applies=None)
    terms.update(change)
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: {})
    day = "2026-12-27"
    result = prebooking_collection._prospective_collection(
        network_participation.NMCT_PRACTICE_ID, payer, benefits, match, price, services,
        {"source": "clinic_library_contract"}, False, place_of_service="11", service_date=day,
        billing_protection={"status": protection, "identity_binding": match["binding"], "service_date": day,
                            "reference": "test", "verified_at": "2026-12-27T00:00:00Z"})
    assert result["amount_cents"] == expected
    if expected:
        assert result["basis"] == "office_copay" and "refund" in result["reason"]
        assert terms["oop_remaining_cents"] is None and not price["complete"]
        from app.insurance import prebooking_cash
        final = prebooking_cash.finalize({"coverage": {"status": "active_today"}, "collection": result,
            "financial_gaps": ["out_of_pocket", "deductible"]}, network_participation.NMCT_PRACTICE_ID,
            {"stediId": payer}, day, services)
        assert final["collection"]["decision"] == "partial"
        assert final["collection"]["estimated_patient_responsibility_cents"] is None
        assert final["payer_call"] is None


@pytest.mark.parametrize("paid,expected", [(500, 1000), (1500, 0)])
def test_missing_oop_never_recollects_a_paid_copay(monkeypatch, paid, expected):
    match, benefits, price, services = office_case()
    benefits.update(plan_details={"names": ["Employer PPO"]}, oop_remaining_cents=None)
    price["lines"][0]["benefits"].update(oop_remaining_cents=None)
    monkeypatch.setattr(prebooking_collection, "configured_policy", lambda *_: {})
    result = prebooking_collection._prospective_collection(
        network_participation.NMCT_PRACTICE_ID, "CUSTOM", benefits, match, price, services,
        {"source": "clinic_library_contract"}, False, place_of_service="11", service_date="2026-12-27",
        review={"payments": {"reference": "test", "amount_cents": paid}})
    assert result["amount_cents"] == expected
