"""Exact commercial SBC coverage exclusions and preserved member evidence."""
from copy import deepcopy

import httpx

from app.insurance import (
    commercial, prebooking_document_rules, prebooking_public_plans,
    prebooking_public_programs, prebooking_public_tables, prebooking_published_terms,
)
from app.insurance.prebooking_document_recovery import DocumentRecovery

DAY = "2026-12-21"
PAYER = {"stediId": "TAZWT", "primaryPayerId": "OSCAR", "displayName": "Oscar Health"}
LINES = [{"id": "office", "code": "99204", "units": 1}]
PROVIDER = {"roles": ["Neurology"]}


def receipt():
    return {
        "payerId": "OSCAR",
        "planDateInformation": {"planBegin": "2026-01-01", "planEnd": "2026-12-31"},
        "subscriber": {"memberId": "SYNTHETIC",
                       "additionalInformation": {"planNetwork": {"name": "Individual Texas EPO"}}},
        "plans": [{"benefits": {
            "statuses": [
                {"service": {"system": "STC", "value": "30"}, "status": "ACTIVE_COVERAGE",
                 "coverageLevel": "INDIVIDUAL", "insuranceType": "EXCLUSIVE_PROVIDER_ORGANIZATION",
                 "planCoverageDescription": "BASE BRONZE"},
                {"service": {"system": "STC", "value": "98"}, "status": "ACTIVE_COVERAGE",
                 "network": {"indicator": "IN_NETWORK"}, "coverageLevel": "INDIVIDUAL"},
            ],
            "outOfPocket": [{"service": {"system": "STC", "value": "30"},
                             "network": {"indicator": "IN_NETWORK"}, "coverageLevel": "INDIVIDUAL",
                             "amount": "10150.00", "timePeriod": "CALENDAR_YEAR",
                             "planCoverageDescription": "BRONZEELITEPCPSAVERPLUS"},
                            {"service": {"system": "STC", "value": "30"},
                             "network": {"indicator": "IN_NETWORK"}, "coverageLevel": "FAMILY",
                             "amount": "20300.00", "timePeriod": "CALENDAR_YEAR",
                             "planCoverageDescription": "BRONZEELITEPCPSAVERPLUS"}],
            "coPayment": [{"service": {"system": "STC", "value": "98"},
                           "network": {"indicator": "IN_NETWORK"}, "coverageLevel": "INDIVIDUAL",
                           "amount": "130.00"}]
        }}],
    }


def sbc_rows():
    return [
        ["Common Medical Event", "Services You\nMay Need", "What You Will Pay", None,
         "Limitations, Exceptions, & Other Important Information"],
        [None, None, "Network Provider (You will pay the least)",
         "Out-of-Network Provider (You will pay the most)", None],
        ["If you visit a provider’s office or clinic", "Primary care visit to treat an injury or illness",
         "$40 copayment/visit", "Not Covered", "Telemedicine cost share applies."],
        [None, "Specialist visit", "$130 copayment/visit not subject to deductible", "Not Covered",
         "Cost share applies to both in-person and telemedicine services."],
        [None, "Other specialist visit", "Not Covered", "$20 copayment", None],
        [None, "Specialist visit", "$130 copayment", "Not Covered", "Except when authorized."],
    ]


def document(payload, monkeypatch):
    scope = prebooking_public_programs.catalog_scope(payload, DAY)
    assert scope
    variants = [f"https://{prebooking_public_programs.OSCAR_CDN}/2026/TX/sbc/2026_20069TX01000050{i}.pdf" for i in (0, 1)]
    names = {"Bronze Elite + PCP Saver Plus": variants}
    catalogue = "<html>" + "".join(
        f'<div><div><h3>{name}</h3></div><p>Summary of Benefits and Coverage</p><a href="{url}">Download</a></div>'
        for name, urls in names.items() for url in urls
    ) + "</html>"
    rows = prebooking_public_tables.scoped_rows(sbc_rows())
    assert rows == ["out-of-network Primary care visit to treat an injury or illness Not Covered",
                    "out-of-network Specialist visit Not Covered"]
    cover = ("Summary of Benefits and Coverage: Coverage Period: 01/01/2026 - 12/31/2026 "
             "Oscar: Bronze Elite + PCP Saver Plus Plan Coverage for: Individual + Family | Plan Type: EPO "
             "What is the out-of-pocket limit for this plan? $10,150 individual / $20,300 family")
    monkeypatch.setattr(prebooking_public_plans, "_download",
                        lambda url, domains: catalogue.encode() if url == scope["catalog_url"] else url.encode())
    monkeypatch.setattr(prebooking_public_plans, "_pdf_pages", lambda *a, **kw:
                        [cover, "\n".join("[Benefit row] " + row for row in rows)])
    selected, = prebooking_public_programs.catalog_documents(payload, PAYER, DAY).values()
    assert set(selected["variant_urls"]) == set(variants)
    return prebooking_public_plans.read_document("Oscar Health", selected, "cost_sharing", "general", PAYER)


def test_exact_sbc_noncoverage_is_selected_and_has_no_financial_values(monkeypatch):
    payload = receipt()
    doc = document(payload, monkeypatch)
    recovery = DocumentRecovery("synthetic", PAYER, payload, DAY)
    recovery.results = {"public:program_0:service_limits:specialist": doc}
    rules = recovery.validated_rules(payload, None, LINES, PROVIDER, "11", "out_of_network")
    rule_handle, = rules
    rule = rules[rule_handle]
    assert rule["kind"] == "service_noncoverage"
    assert rule["identified_product"] == "Bronze Elite + PCP Saver Plus"
    assert "copay_cents" not in rule and "coinsurance_percent" not in rule
    payload = recovery.select_rule(rule_handle, payload)
    terms = {"active": True, "network_status": "out_of_network", "service_coverage_confirmed": None}
    prebooking_published_terms.apply(terms, payload, {}, "99204", DAY, {"place_of_service": "11"}, False)
    assert terms["service_coverage_confirmed"] is False and terms["service_noncovered_public"]
    assert terms["requires_review"] and terms.get("copay_cents") is None
    assert len(terms["prospective_public_plan_rule"]["sources"][0]["variant_sources"]) == 2
    assert terms["prospective_public_plan_rule"]["identified_product"] == "Bronze Elite + PCP Saver Plus"


def test_noncoverage_rejected_for_unmatched_or_indeterminate_scope(monkeypatch):
    payload = receipt()
    doc = document(payload, monkeypatch)
    for changed in (
        {**payload, "payerId": "OTHER"},
        {**payload, "plans": payload["plans"] * 2},
        {**payload, "subscriber": {"additionalInformation": {"planNetwork": {"name": "Other"}}}},
    ):
        assert not prebooking_public_programs.catalog_documents(changed, PAYER, DAY)
        assert not prebooking_document_rules.candidates({"doc": doc}, changed, None, DAY, LINES, PROVIDER, "11")
    assert not prebooking_public_programs.catalog_documents(payload, PAYER, "2027-01-01")
    assert not prebooking_document_rules.candidates({"doc": doc}, payload, None, DAY, LINES, PROVIDER, "02")
    assert not prebooking_document_rules.candidates({"doc": doc}, payload, None, DAY, LINES, {}, "11")


def test_noncoverage_preserves_payer_coverage_and_approved_authorization(monkeypatch):
    payload = receipt()
    rule, = prebooking_document_rules.candidates({"doc": document(payload, monkeypatch)}, payload, None, DAY, LINES, PROVIDER, "11").values()
    payload["_prebooking_document_rules"] = {"99204": rule}
    for network in ("OUT_OF_NETWORK", "IN_AND_OUT_OF_NETWORK"):
        stronger = deepcopy(payload)
        stronger["plans"][0]["benefits"]["statuses"][1]["network"]["indicator"] = network
        terms = {"active": True, "network_status": "out_of_network", "service_coverage_confirmed": None}
        prebooking_published_terms.apply(terms, stronger, {}, "99204", DAY, {"place_of_service": "11"}, False)
        assert not terms.get("service_noncovered_public")
        assert terms["requires_review"] and terms["service_noncoverage_conflict"]
    terms = {"active": True, "network_status": "out_of_network", "requirements": {"authorization": {"status": "valid"}}}
    prebooking_published_terms.apply(terms, payload, {}, "99204", DAY, {"place_of_service": "11"}, False)
    assert not terms.get("service_noncovered_public")


def test_payer_wide_network_scope_needs_current_identity_provider_and_no_alternate_network():
    from app.insurance import network_participation
    payload = {**receipt(), "provider": {"npi": "1234567893"}}
    comparison = {"match_version": 2, "status": "matched", "binding": "synthetic"}
    context = {"rendering_npi": "1234567893"}
    def bound(reply, match=comparison, visit=context, day=DAY):
        return network_participation.payer_wide_scope_bound(reply, PAYER, visit,
            {"active": True, "service_date_matches": True, "plan_details": commercial.plan_details(reply)}, match, day)
    assert bound(payload)
    assert not bound(payload, match={})
    assert not bound(payload, visit={"rendering_npi": "1234567890"})
    assert not bound({**payload, "payerId": "UNVERIFIED"})
    assert not bound({**payload, "plans": payload["plans"] * 2})
    alternate = deepcopy(payload)
    alternate["subscriber"]["additionalInformation"]["planNetwork"]["name"] = "UnitedHealthcare Choice Plus EPO"
    assert not bound(alternate)
    alternate = deepcopy(payload)
    alternate["plans"][0]["benefits"]["statuses"][0]["relatedEntities"] = [
        {"type": "PARTY_PERFORMING_VERIFICATION", "payerId": "OTHER"}]
    assert not bound(alternate)
    expired = deepcopy(payload)
    expired["plans"][0]["dates"] = {"plan": {"start": "2025-01-01", "end": "2025-12-31"}}
    assert not bound(expired)


def test_confirmed_noncoverage_is_explicit_hold_not_verified_zero_or_payment(monkeypatch):
    from app.insurance import prebooking_cash, prebooking_benefit_review
    terms = {"active": True, "service_noncovered_public": True, "service_coverage_confirmed": False}
    scope = {"benefits": {"active": True, "network_status": "out_of_network", "network_source": "clinic_no_insurer_contract"},
             "comparison": {"match_version": 2, "status": "matched", "binding": "synthetic"},
             "priced_rows": {"office": {"benefits": terms}}, "review": {"selected_ids": ["office"]}}
    result = {"network_status": "out_of_network", "coverage": {"status": "active_today"}, "_pricing_scope": scope,
              "plan_name": "Example EPO", "plan_type": "EPO", "collection": {"amount_cents": None, "basis": "needs_review"},
              "patient_given_name": "Synthetic", "patient_family_name": "Patient", "financial_gaps": ["cost_sharing", "payer_allowance"]}
    assert prebooking_benefit_review.public_noncoverage(result)
    assert not prebooking_benefit_review.public_noncoverage({**result, "_pricing_scope": {**scope, "review": {"selected_ids": ["office", "other"]}}})
    assert not prebooking_benefit_review.public_noncoverage({**result, "deposit_protected": True})
    final = prebooking_cash.finalize(result, "primary", PAYER, DAY, LINES)
    assert final["eligibility_verification"] == "verified_active"
    assert final["collection"]["decision"] == "hold" and final["collection"]["amount_cents"] == 0
    assert final["collection"]["basis"] == "out_of_network_service_excluded"
    assert final["collection"]["estimated_patient_responsibility_cents"] is None
    assert final["booking_readiness"]["status"] == "do_not_schedule"
    assert not final["payer_call"] and final["next_steps"][0]["why"] == "service_noncovered"
    assert not prebooking_benefit_review.supported_collection(final)
    from app.insurance import prebooking_collection
    monkeypatch.setattr(prebooking_cash, "quote", lambda *args, **kwargs: {"amount_cents": 12500, "items": [{"code": "99204", "units": 1, "amount_cents": 12500}], "source": "Approved synthetic clinic rate"})
    explicitly_elected = prebooking_cash.finalize({**result, "payment_preference": "self_pay",
        "collection_blocker": prebooking_collection.PUBLIC_NONCOVERAGE_BLOCKER}, "primary", PAYER, DAY, LINES)
    assert explicitly_elected["collection"]["decision"] == "self_pay"
    assert explicitly_elected["collection"]["amount_cents"] == 12500
    assert explicitly_elected["booking_readiness"]["status"] == "ready"
    assert prebooking_collection.operational_blocker({}, {"lines": [{"benefits": {"service_noncoverage_conflict": True}}]})


def test_catalog_consensus_rejects_conflicting_or_unparsed_same_name_variant(monkeypatch):
    payload = receipt()
    doc = document(payload, monkeypatch)
    urls = doc["variant_urls"]
    cover = doc["first_page"]
    monkeypatch.setattr(prebooking_public_plans, "_pdf_pages",
                        lambda content, **kw: [cover, "[Benefit row] out-of-network Specialist visit Not Covered"
                                               if urls[0] in content.decode() else ""])
    mixed = prebooking_public_plans.read_document("Oscar Health", doc, "cost_sharing", "general", PAYER)
    assert not prebooking_document_rules.candidates({"doc": mixed}, payload, None, DAY, LINES, PROVIDER, "11")

    catalogue = (f'<html><div><h3>{doc["label"]}</h3><p>Summary of Benefits and Coverage</p>'
                 f'<a href="{urls[0]}">Download</a></div><div><h3>{doc["label"]}</h3>'
                 '<p>Summary of Benefits and Coverage</p></div></html>')
    monkeypatch.setattr(prebooking_public_plans, "_download", lambda url, domains: catalogue.encode())
    assert not prebooking_public_programs.catalog_documents(payload, PAYER, DAY)


def test_catalog_requires_both_member_annual_limit_anchors(monkeypatch):
    payload = receipt()
    doc = document(payload, monkeypatch)
    payload["plans"][0]["benefits"]["outOfPocket"].pop(0)
    assert not prebooking_document_rules.candidates({"doc": doc}, payload, None, DAY, LINES, PROVIDER, "11")


def test_retained_complete_catalogue_fallback_supports_product_and_benefit_year(monkeypatch):
    def forbidden(*args):
        raise httpx.ConnectError("Official catalogue unavailable")
    monkeypatch.setattr(prebooking_public_plans, "_download", forbidden)
    payload = receipt()
    for label in ("BRONZEELITEPCPSAVERPLUS", "BRONZECLASSIC4700"):
        for row in payload["plans"][0]["benefits"]["outOfPocket"]:
            row["planCoverageDescription"] = label
        doc, = prebooking_public_programs.catalog_documents(payload, PAYER, DAY).values()
        assert len(doc["variant_urls"]) == 2
        assert doc["catalog_snapshot"]["retrieved_on"] == "2026-12-21"
        assert doc["official_catalog"]["product_key"] == label.lower()
        assert all("/2026/TX/sbc/" in url for url in doc["variant_urls"])
    for row in payload["plans"][0]["benefits"]["outOfPocket"]:
        row["planCoverageDescription"] = "BRONZEELITEPCPSAVERPLUS"
    payload["planDateInformation"] = {"planBegin": "2027-01-01", "planEnd": "2027-12-31"}
    doc, = prebooking_public_programs.catalog_documents(payload, PAYER, "2027-01-02").values()
    assert len(doc["variant_urls"]) == 2
    assert all("/2027/TX/sbc/" in url for url in doc["variant_urls"])


def test_excluded_services_do_not_request_a_payer_allowance(monkeypatch):
    from app.api.routers.commercial_estimator import _previsit_range
    from app.api.routers.commercial_flow import commercial_previsit_rate_fallback

    payload = receipt()
    rule, = prebooking_document_rules.candidates({"doc": document(payload, monkeypatch)}, payload, None,
                                                  DAY, LINES, PROVIDER, "11").values()
    payload["_prebooking_document_rules"] = {"99204": rule}
    benefits = {"active": True, "network_status": "out_of_network", "network_source": "clinic_no_insurer_contract",
                "plan_details": commercial.plan_details(payload)}
    source = {"prebooking": True, "rendering_provider": {"npi": "1234567893", "roles": ["Neurology"]}}
    inputs = {"service_date": DAY, "place_of_service": "11"}
    monkeypatch.setattr(commercial_previsit_rate_fallback, "apply_missing_commercial_rates",
                        lambda selected, rates, rules, issues, *args: issues)

    for lines, document_rules, expect_allowance in (
        (LINES, {"99204": rule}, False),
        (LINES, {}, True),
        ([*LINES, {"id": "diagnostic", "code": "95907", "units": 1}], {"99204": rule}, True),
    ):
        payload["_prebooking_document_rules"] = document_rules
        priced, issues = _previsit_range(
            "synthetic", inputs, source, PAYER["stediId"], lines, benefits, payload=payload,
            review={"selected_ids": [line["id"] for line in lines]}, payer_name=PAYER["displayName"])
        office = priced["lines"][0]
        assert bool(office["benefits"].get("service_noncovered_public")) == bool(document_rules)
        assert any("Obtain the payer out-of-network allowed amount" in issue for issue in issues) == expect_allowance
