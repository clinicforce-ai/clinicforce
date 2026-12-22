"""Regression tests for patient-free public research and financially relevant evidence."""
from __future__ import annotations

import asyncio
import io
import json

import httpx
import pytest

from app.insurance import (commercial, prebooking_document_rules, prebooking_evidence,
    prebooking_pbp, prebooking_public_plans, prebooking_public_rates, prebooking_public_tables,
    stedi)
from app.insurance.stedi_benefits.fields import financial_source_errors
from testing.prebooking_production_replay import RetainedTransport


@pytest.mark.parametrize('network, deductible, copay, coins, oop, expected', [
    ('in_network', 3000, 2500, '20', 8000, 8000),
    ('in_network', 0, 2500, '0', 100000, 2500),
    ('out_of_network', 3000, 2500, '20', 100000, 8900),
    ('out_of_network', 3000, 0, '20', 100000, 6400),
])
def test_deterministic_reference_calculation_without_submitted_charge(network, deductible, copay, coins, oop, expected):
    terms = {'active': True, 'coverage_level': 'individual', 'network_status': network,
        'network_source': 'payer_participation_message', 'deductible_remaining_cents': deductible,
        'deductible_applies': bool(deductible), 'copay_cents': copay, 'coinsurance_percent': coins,
        'oop_remaining_cents': oop}
    basis = 'clinic_contract' if network == 'in_network' else 'bcbstx_rate_fallback'
    rules = {'cost_share': 'cumulative', 'prospective_accumulators': True,
             'allow_out_of_network_reference': True, 'allowed_basis': basis}
    result = commercial.estimate([{'code': '99214', 'allowed_cents': 10000, 'units': 2,
                                   'allowed_source': basis, 'rate_id': 'verified-fee'}], terms, rules)
    assert result['patient_cents'] == expected
    assert result['patient_cents'] + result['plan_cents'] == 20000
    assert sum(result[key] for key in ('charged_deductible_cents', 'charged_copay_cents', 'charged_coinsurance_cents')) == expected
    if network == 'out_of_network':
        with pytest.raises(commercial.CommercialError):
            commercial.estimate([{'code': '99214', 'allowed_cents': 10000, 'units': 2,
                                  'allowed_source': basis, 'rate_id': 'verified-fee'}], terms,
                                 {**rules, 'allow_out_of_network_reference': False})


def test_dynamic_verified_publisher_deep_discovery(monkeypatch):
    root = 'https://www.example-plan.org/'
    docs = {'https://www.example-plan.org/' + ('members' * i):
        f'<a href="{root}{"members" * (i + 1)}">Member resources</a>'.encode() for i in range(7)}
    docs[root + 'members' * 7] = b'<a href="/2026-example-plan-sbc.pdf">Example Plan Summary of Benefits</a>'
    calls = []
    def download(url, domains):
        calls.append(url)
        assert domains == ('example-plan.org',)
        return docs[url]
    monkeypatch.setattr(prebooking_public_plans, '_download', download)
    directory = {'displayName': 'Example Health', 'urls': {'website': root}}
    result = prebooking_public_plans.discover_documents('Example Health', ['Example Plan'], '2026', directory)
    assert result['doc_0']['url'] == root + '2026-example-plan-sbc.pdf'
    assert len(calls) == 8
    assert prebooking_public_plans._publishers('Unrelated', directory) == []


def test_table_network_and_combined_cost_rule():
    rows = prebooking_public_tables.scoped_rows([
        ['Service', 'In-Network', 'Out-of-Network'],
        ['Specialist office visit', '$30 copay per visit plus 10% coinsurance after deductible', '$80 copay per visit, deductible waived'],
    ])
    first, second = map(prebooking_document_rules._explicit_rule, rows)
    assert (first['copay_cents'], first['coinsurance_percent'], first['network']) == (3000, '10', 'in_network')
    assert (second['copay_cents'], second['deductible_applies'], second['network']) == (8000, False, 'out_of_network')
    assert prebooking_document_rules._explicit_rule('In-network specialist $20 copay or 10% coinsurance, deductible waived.') is None


@pytest.mark.parametrize('value, code, invalid', [('12000000', 'F', False), ('12000000', 'B', True), ('-1', 'F', True)])
def test_large_plan_limits_do_not_masquerade_as_bad_copays(value, code, invalid):
    errors = financial_source_errors([{'code': code, 'benefitAmount': value, 'evidence_path': 'benefit:1'}])
    assert bool(errors) is invalid


def test_pbp_out_of_network_rules_are_separate_and_scope_bound():
    row = {'pbp_c_oon_out_mc_bendesc_cats': '7d;8b1', 'pbp_c_oon_outpt_ded_yn': '2',
        'pbp_c_oon_outpt_maxplan_yn': '2', 'pbp_c_oon_outpt_copay_yn': '2',
        'pbp_c_oon_outpt_coins_yn': '1', 'pbp_c_oon_outpt_coins_min_pct': '40', 'pbp_c_oon_outpt_coins_max_pct': '40'}
    annual = {'pbp_d_oon_deduct_yn': '1', 'pbp_d_oon_deduct_m_yn': '1', 'pbp_d_comb_deduct_yn': '2'}
    result = prebooking_pbp.out_of_network_rules([row], annual, prebooking_public_plans._fixed, prebooking_public_plans._fixed_percent)
    assert set(result) == {'specialist_office', 'diagnostic_radiology'}
    assert result['specialist_office']['coinsurance_percent'] == '40'
    assert result['specialist_office']['deductible_applies'] is True
    assert not prebooking_pbp.out_of_network_rules([row, row], annual, prebooking_public_plans._fixed, prebooking_public_plans._fixed_percent)


def test_explicit_family_rule_requires_plan_wide_scope():
    assert prebooking_document_rules._family_rule('In-network embedded individual out-of-pocket maximum applies to all covered medical services.')['mode'] == 'embedded'
    assert prebooking_document_rules._family_rule('In-network non-embedded individual deductible applies to all covered medical services.') is None
    assert prebooking_document_rules._family_rule('In-network aggregate family deductible may apply.') is None


@pytest.mark.parametrize('used, expected', [(0, True), (5000, True), (5001, False)])
def test_shared_remaining_deductible_absorbs_approved_procedure_rate(used, expected):
    line = {'code': '95886', 'allowed_cents': 10000, 'units': 1, 'allowed_basis': 'payer_fee_schedule',
            'rate_resolution': {'status': 'RESOLVED'}, 'issues': ['Confirm which copay or coinsurance term applies, including any visit-count conditions.']}
    terms = {'network_status': 'in_network', 'deductible_applies': True, 'deductible_id': 'D', 'oop_id': 'O',
             'deductible_remaining_cents': 15000, 'oop_remaining_cents': 100000, 'cost_share_sequence': 'deductible_first'}
    assert prebooking_evidence.full_deductible_covers_line(line, terms, [line, {'code': '95911'}],
        deductible_used=used, prospective=True) is expected


def test_public_file_rate_extraction_binds_plan_provider_pos_and_conflicts():
    query = {'product': 'exampleplan', 'plan_ids': ['123456789'], 'npi': '1234567890', 'tin': '123456789',
             'pos': '11', 'day': '2026-12-18', 'codes': ['95886'], 'network': 'in_network'}
    index = {'reporting_structure': [{'reporting_plans': [{'plan_name': 'Example Plan', 'plan_id': '123456789'}],
        'in_network_files': [{'location': 'https://files.example.org/2026.json.gz'}]}]}
    assert prebooking_public_rates._matching_files(io.BytesIO(json.dumps(index).encode()), query) == {'https://files.example.org/2026.json.gz'}
    price = {'negotiated_type': 'negotiated', 'billing_class': 'professional', 'service_code': ['11'],
             'expiration_date': '2026-12-31', 'negotiated_rate': 125.99}
    data = {'in_network': [{'billing_code': '95886', 'billing_code_type': 'CPT', 'negotiation_arrangement': 'ffs',
        'negotiated_rates': [{'provider_references': [1], 'negotiated_prices': [price, {**price, 'service_code': ['22'], 'negotiated_rate': 500}, {**price, 'negotiated_rate': 126}]}]}]}
    assert prebooking_public_rates._matched_rates(io.BytesIO(json.dumps(data).encode()), query, {1}) == {'95886': {12599, 12600}}
    assert not prebooking_public_rates._matched_rates(io.BytesIO(json.dumps(data).encode()), query, {2})
    oon = {'out_of_network': [{'billing_code': '95886', 'billing_code_type': 'CPT', 'allowed_amounts': [
        {'tin': {'type': 'ein', 'value': query['tin']}, 'service_code': ['11'], 'payments': [
            {'allowed_amount': 90, 'providers': [{'npi': [int(query['npi'])], 'billed_charge': 200}]}]}]}]}
    assert prebooking_public_rates._historical_oon_rates(io.BytesIO(json.dumps(oon).encode()), query) == {'95886': {9000}}


def test_historical_replay_executes_client_and_blocks_unmatched_secondary_posts():
    body = {'payerId': 'PAYER', 'provider': {'npi': '1234567890'},
            'subscriber': {'memberId': 'EXAMPLE', 'dateOfBirth': '1980-01-01', 'name': {'person': {'firstName': 'Example', 'lastName': 'Person'}}},
            'encounter': {'services': [{'system': 'STC', 'value': '30'}]}}
    transport = RetainedTransport([(body, {'payerId': 'PAYER', 'id': 'ec_example'})])
    client = stedi.Client(stedi.Settings('test', 'synthetic-key'), transport=transport)
    async def run():
        assert (await client.check(body))['outcome'] == 'complete'
        assert (await client.check({**body, 'payerId': 'SECONDARY'}))['outcome'] == 'payer_error'
        async with httpx.AsyncClient(transport=transport) as http:
            assert (await http.post('https://healthcare.us.stedi.com/example-cob', json=body)).status_code == 422
    asyncio.run(run())
    assert [result['receipt_available'] for result in transport.used] == [True, False, False]
    assert transport.used[-1]['kind'] == 'coordination_or_discovery'


@pytest.mark.parametrize('mode, plan, percent, expected', [
    ('standard_medigap', 'G', None, 3000), ('standard_medigap', 'F', None, 0),
    ('verified_secondary_percentage', None, '50', 4450), ('verified_secondary_percentage', None, '100', 0),
])
def test_secondary_payment_is_applied_to_primary_share(mode, plan, percent, expected):
    from app.insurance import prebooking_secondary
    primary = {'patient_cents': 8900, 'charged_deductible_cents': 3000}
    assert prebooking_secondary.residual_cents(primary, {'mode': mode, 'plan': plan, 'percent': percent}) == expected


def test_secondary_percentage_requires_explicit_coordination_language(monkeypatch):
    from app.insurance import prebooking_secondary
    note = 'SECONDARY PAYS 50% OF PRIMARY PLAN MEMBER COST SHARING; NO SEPARATE DEDUCTIBLE OR LIMIT'
    row = {'code': 'D', 'serviceTypeCodes': ['30'], 'messages': [note], 'evidence_path': 'source:0'}
    monkeypatch.setattr(prebooking_secondary, '_stedi_entries', lambda _: [row])
    assert prebooking_secondary._explicit_secondary_payment({}, '2026-12-18') == ('50', ['source:0'])
    row['messages'] = ['50% coinsurance']
    assert prebooking_secondary._explicit_secondary_payment({}, '2026-12-18') is None


def test_scanned_public_plan_pdf_ocr():
    import fitz
    import shutil
    if not shutil.which('tesseract'):
        pytest.skip('Tesseract is installed in the production backend image.')
    with fitz.open() as original:
        page = original.new_page()
        page.insert_text((70, 80), 'EXAMPLE PLAN 2026', fontsize=22)
        page.insert_text((70, 120), 'Specialist visit $40 copay', fontsize=22)
        pixels = page.get_pixmap(dpi=150)
        with fitz.open() as scan:
            scanned = scan.new_page()
            scanned.insert_image(scanned.rect, pixmap=pixels)
            content = scan.tobytes()
    pages = prebooking_public_plans._pdf_pages(content)
    assert len(pages) == 1 and 'Specialist visit' in pages[0]
    assert prebooking_public_plans.search_pages(pages, 'cost_sharing', 'specialist')


@pytest.mark.parametrize('individual, family, expected', [(430604, 798315, 430604), (0, 500000, None), (100, 500000, None)])
def test_unknown_family_rule_only_uses_mathematically_nonbinding_cap(individual, family, expected):
    terms = {'network_status': 'in_network', 'oop_balance_scope': 'family_rule_unverified',
             'accumulator_evidence': {'oop': {'in_network': {'individual': {'remaining_cents': individual, 'conflict': False},
                                      'family': {'remaining_cents': family, 'conflict': False}}}}}
    assert prebooking_evidence.nonbinding_family_bound(terms, 'oop', 6000) == expected
    assert terms.get('oop_remaining_cents') is None


def test_historical_replay_continues_checkpoint_without_reposting(monkeypatch):
    from app.api.routers.staff_flow import staff_prebooking_financial_recovery as recovery
    from app.insurance import prebooking_runtime, prebooking_transactions, stedi_financial, stedi_payers
    from testing.prebooking_production_replay import run_agent
    from unittest.mock import AsyncMock
    body = {"payerId": "PAYER", "provider": {"npi": "1234567890"}, "subscriber": {"memberId": "TEST"},
            "encounter": {"services": [{"system": "STC", "value": "30"}]}}
    retained = {"id": "ec_example", "payerId": "PAYER"}
    monkeypatch.setattr(stedi_financial, "credentials", lambda _: "synthetic-key")
    monkeypatch.setattr(stedi_payers, "search_payer", AsyncMock(return_value=None))
    observed = []
    async def reprice(calculate, **kwargs):
        execution = prebooking_runtime.current.get()
        observed.append(execution.checkpoint.copy())
        reply = await prebooking_transactions.recorded("eligibility", body, lambda: kwargs["client"].check(body))
        assert reply["payload"] == retained
        await execution.save_checkpoint({"prior": True})
        reason = "tool_budget_exhausted" if len(observed) == 1 else "benefits_reconciled"
        return {"benefit_review": {"stop_reason": reason}}, retained, set()
    monkeypatch.setattr(recovery, "reprice", reprice)
    _, _, trace = asyncio.run(run_agent("example", {}, {}, {"stediId": "PAYER", "displayName": "Example"},
                                      {}, retained, "2026-12-18", [], [(body, retained)]))
    assert observed == [{}, {"prior": True}]
    assert trace["leases"] == [{"attempt": 1, "stop_reason": "tool_budget_exhausted"}, {"attempt": 2, "stop_reason": "benefits_reconciled"}]
    assert len(trace["retained_inquiry_requests"]) == 1


def test_nameless_plan_resumes_only_its_original_financial_checkpoint():
    # A valid primary coverage response may not identify any plan product.
    primary = {"id": "ec_original", "subscriber": {"memberId": "EXAMPLE"}, "plans": []}
    args = ["practice", {"member_id": "EXAMPLE", "birth_date": "1980-01-01"},
            {"place_of_service": "10"}, {"stediId": "EXAMPLE"}, {"npi": "1234567893"},
            "2026-12-18", [{"id": "99213:0", "code": "99213", "units": 1}]]
    binding = prebooking_evidence.checkpoint_binding(*args, primary)
    primary["_service_payloads"] = {"98": primary}
    assert prebooking_evidence.checkpoint_binding(*args, primary) == binding
    saved = {**binding, "evidence": {**primary, "_prebooking_card_contact": "example"},
             "scopes": [["inspect_raw_271", "original"]]}
    assert prebooking_evidence.checkpoint_matches(saved, binding, primary)
    # Changed member, date, setting, rendering context, service, or receipt
    # cannot inherit the previous execution's completed investigation.
    for index, replacement in [(0, "other-practice"), (1, {"member_id": "OTHER"}),
                               (2, {"place_of_service": "11"}), (4, {"npi": "other"}),
                               (5, "2026-12-19"), (6, [{"code": "99204", "units": 1}])]:
        changed = list(args)
        changed[index] = replacement
        assert not prebooking_evidence.checkpoint_matches(saved, prebooking_evidence.checkpoint_binding(*changed, primary), primary)
    different = {**primary, "id": "ec_new"}
    assert not prebooking_evidence.checkpoint_matches(saved, prebooking_evidence.checkpoint_binding(*args, different), different)


@pytest.mark.parametrize("individual,family,expected", [
    (488000, 995710, 2500), (500, 500, 500), (500, 995710, None),
    (488000, None, None), (0, 995710, None),
])
def test_separate_pure_copay_does_not_use_exhausted_general_limit(individual, family, expected):
    from app.insurance import commercial
    terms = {"active": True, "coverage_level": "individual", "network_status": "in_network", "separate_copay_limit": True,
             "copay_limit_ids": ["copay-individual"], "copay_family_limit_ids": ["copay-family"],
             "copay_remaining_cents": individual, "copay_family_remaining_cents": family,
             "copay_cents": 2500, "coinsurance_percent": "0", "deductible_applies": False,
             "deductible_remaining_cents": 6135, "oop_remaining_cents": 0,
             "accumulator_evidence": {"oop": {"in_network": {"family": {"remaining_cents": 145337}}}}}
    lines = [{"code": "99214", "units": 1}]
    rates = [{"code": "99214", "allowed_cents": 15000}]
    bounds, _ = prebooking_evidence.invariant_calculation_inputs(terms, 15000, lines, rates)
    if expected is None:
        assert bounds == {}
    else:
        assert bounds["separate_copay_limit"] is False
        estimate = commercial.estimate([{**lines[0], "allowed_cents": 15000}],
            {**terms, **bounds}, {"cost_share": "payer_returned"})
        assert estimate["patient_cents"] == expected
        assert estimate["plan_cents"] == 15000 - expected
    assert terms["oop_remaining_cents"] == 0


@pytest.mark.parametrize("spent,remaining,shared,expected", [
    ([0, 105631], [680000, 574369], [1190000, 1077149], 574369),
    ([0, 680000], [680000, 0], [1190000], 0),
    ([0, 105631], [680000, 570000], [1190000], None),
    ([0, 105631], [680000, 574369], [0], 0),
])
def test_disputed_oop_snapshot_bound_preserves_all_candidates(spent, remaining, shared, expected):
    from app.insurance.stedi_benefits.accumulator_evidence import nonbinding_oop_floor
    rows = [{"inPlanNetworkIndicatorCode": tier, "timeQualifierCode": period,
             "benefitAmount": str(amount / 100)}
            for tier, period, amounts in [("Y", "23", [680000]), ("Y", "24", spent),
                                          ("Y", "29", remaining), ("W", "29", shared)]
            for amount in amounts]
    assert nonbinding_oop_floor(rows) == expected


@pytest.mark.parametrize("pos,expected", [("11", False), ("10", True), ("02", True)])
def test_virtual_visit_adds_recommended_stedi_category(pos, expected):
    assert ("9" in prebooking_evidence.inquiry_categories({"code": "99213"}, pos)) == expected
    assert "9" not in prebooking_evidence.inquiry_categories({"code": "95886"}, pos)


def test_combined_network_ceiling_is_distinct_from_in_network_ceiling():
    from app.insurance.stedi_benefits.accumulators import _reconcile_individual_oop
    from app.insurance.stedi_benefits.accumulator_evidence import balance

    rows = [{"code": "G", "evidence_path": f"row:{index}", "plan_index": 0,
             "coverageLevelCode": "IND", "serviceTypeCodes": ["30"],
             "inPlanNetworkIndicatorCode": tier, "timeQualifierCode": period,
             "benefitAmount": str(amount / 100), "messages": ["COMBINED"] if tier == "W" else []}
            for index, (tier, period, amount) in enumerate([
                ("Y", "23", 670000), ("Y", "24", 31261), ("Y", "29", 638739),
                ("W", "23", 1010000), ("W", "24", 31261), ("W", "29", 978739)])]
    individual = balance(rows[:3])
    terms = {"network_status": "in_network", "oop_annual_cents": None,
             "oop_annual_conflict_ids": ["row:0", "row:3"],
             "review_reasons": ["The payer returned a conflicting annual individual out-of-pocket maximum."]}
    _reconcile_individual_oop(terms, individual, rows[:3], rows)
    assert terms["oop_annual_cents"] == 670000
    assert terms["oop_annual_conflict_ids"] == []
    assert terms["reconciled_oop_annual_conflict_ids"] == ["row:0", "row:3"]
    assert individual["remaining_cents"] == 638739
    assert balance(rows[3:])["remaining_cents"] == 978739


def test_telehealth_pbp_waives_deductible_and_returns_zero_cost_share():
    source = {"pbp_b7j_" + key: value for key, value in {
        "bendesc_yn": "1", "ded_yn": "2", "maxenr_yn": "2", "mc_bendesc_cats": "4b;7a;7d;",
        "copay_yn": "1", "copay_mc_amt_min": "0.00", "copay_mc_amt_max": "0.00",
        "coins_yn": "2", "auth_yn": "2", "refer_yn": "2"}.items()}
    rules = prebooking_pbp.telehealth_rules(source, lambda _: False, prebooking_public_plans._fixed,
                                           prebooking_public_plans._fixed_percent)
    assert rules["telehealth_specialist"] == {"copay_cents": 0, "coinsurance_percent": "0",
        "deductible_applies": False, "period": "VISIT", "cost_share_sequence": "deductible_first",
        "authorization_required": False, "referral_required": False}
    terms = {"active": True, "coverage_level": "individual", "network_status": "in_network",
             "copay_cents": 0, "coinsurance_percent": "0", "deductible_applies": False}
    result = commercial.estimate([{"code": "99213", "units": 1, "allowed_cents": 9633}], terms,
                                 {"cost_share": "coinsurance"})
    assert result["patient_cents"] == 0 and result["plan_cents"] == 9633


def test_neurological_category_inquiry_requires_explicit_diagnostic_terms():
    from testing.test_prebooking_financial_agent import payer_response
    primary = payer_response("30")
    source = payer_response("98")
    terms = source["plans"][0]["benefits"]
    terms["coPayment"] = [{"service": {"system": "STC", "value": "98"},
                           "benefitAmount": "25", "messages": ["Specialist Office Visit"]}]
    primary["_service_payloads"] = {"98": source}
    assert prebooking_evidence.inquiry_categories({"code": "95886"}) == {"73", "98"}
    assert prebooking_evidence.diagnostic_payload(primary, primary, "95886") is None
    terms["coPayment"][0]["messages"] = ["Diagnostic Medical Procedure"]
    assert prebooking_evidence.diagnostic_payload(primary, primary, "95886") is source


def test_retained_general_remote_rows_avoid_a_redundant_category_inquiry():
    from testing.test_prebooking_financial_agent import payer_response

    primary = payer_response("30")
    primary["plans"][0]["benefits"]["coPayment"] = [
        {"service": {"system": "STC", "value": "9"}, "benefitAmount": "0", "messages": ["Virtual telemedicine visit"]}]
    assert prebooking_evidence.remote_payload(primary, None, "99213", "10") is primary
    assert prebooking_evidence.remote_payload(primary, None, "99213", "11") is None
    result = {"_pricing_scope": {"priced_rows": {"line": {"code": "99213", "benefits": {
        "resolved_service_type": "9", "copay_cents": 0, "coinsurance_percent": "0"}}}}}
    assert prebooking_evidence.returned_remote_category(result) == {"9"}
    result["_pricing_scope"]["priced_rows"]["line"]["benefits"]["copay_cents"] = None
    assert prebooking_evidence.returned_remote_category(result) == set()


@pytest.mark.parametrize("problem", [None, "different_member", "expired", "reversed", "missing_chart", "third_policy"])
def test_retained_order_does_not_discard_secondary_or_invent_chart_fields(problem):
    from testing.prebooking_production_replay import retained_ordered_policy

    source = {"_patient_id": "synthetic-chart", "coverage_id": "primary", "active_coverages": 2,
              "coverage_records": [
                  {"id": "primary", "status": "active", "order": 1, "member_id": "SYNTHETIC-A", "payer": ["Medicare"]},
                  {"id": "secondary", "status": "active", "order": 2, "member_id": "SYNTHETIC-B", "payer": ["Blue Cross"]}]}
    details = {"member_id": "SYNTHETIC-A"}
    if problem == "different_member":
        details["member_id"] = "OTHER"
    elif problem == "expired":
        source["coverage_records"][1]["period"] = {"end": "2026-12-01"}
    elif problem == "reversed":
        source["coverage_records"][0]["order"] = 2
    elif problem == "missing_chart":
        source.pop("_patient_id")
    elif problem == "third_policy":
        source["active_coverages"] = 3
    result = retained_ordered_policy(source, details, "2026-12-17")
    if problem:
        assert result is None
    else:
        assert result["service_date"] == "2026-12-17" and result["active_count"] == 2
        assert result["source"]["_patient_id"] == result["other_policies"][0]["source"]["_patient_id"]
        assert result["other_policies"][0]["order"] == 2
        assert "subscriber_given_name" not in result["other_policies"][0]


@pytest.mark.parametrize("group,code,expected", [("12345", "99213", "Not required"),
                                                ("90713", "99213", "Verification required"),
                                                ("12345", "99214", "Verification required"),
                                                ("", "99213", "Verification required")])
def test_prospective_uhc_ppo_standard_office_requirements_are_bound_to_current_direct_group(monkeypatch, group, code, expected):
    from app.insurance.requirements import uhc_texas, public_source_lookup

    page = ("Medicare Advantage prior authorization requirements Effective December 1, 2026 Plans included "
            "Delegated plans Texas HealthTexas 90713 WellMed 90029 Procedures and services 99214")
    monkeypatch.setattr(public_source_lookup, "_read", lambda *_: (page, "synthetic-hash"))
    result = {"stedi_payer": {"id": "KMQTZ"}, "codes": [{"code": code}],
              "identity": {"status": "matched", "binding": "synthetic-binding", "match_version": 2}}
    benefits = {"active": True, "network_status": "in_network", "service_date_matches": None}
    context = {"service_date": "2026-12-22", "group_number": group, "pos": "11",
               "rendering_npi": "1234567893", "plans": ["LPPO-Example Medicare Advantage PPO"]}
    requirements = {kind: {"status": "Verification required", "reason": "No exact payer requirement", "sources": []}
                    for kind in ("authorization", "referral")}
    uhc_texas.prospective_ppo_office(result, benefits, context, requirements)
    assert requirements["authorization"]["status"] == expected
    assert requirements["referral"]["status"] == expected
