"""Independent matching and projection of recent historical 835 allowances."""
from copy import deepcopy

import pytest

from app.insurance import prebooking_historical_rates as historical, prebooking_reference_pricing


def case():
    payer = {"stediId": "EXAMPLE", "displayName": "Example Commercial"}
    product = {"names": ["Example Employer PPO"], "group_number": "EXAMPLE-GROUP"}
    provider = {"billing_npi": "1234567893", "rendering_npi": "1234567893",
                "location_id": "example-office", "place_of_service": "11"}
    policy = {"source": {"_patient_id": "sample-chart"}}
    details = {"member_id": "EXAMPLE", "birth_date": "1980-01-01"}
    selected = [{"id": "99213:0", "code": "99213", "units": 1, "modifiers": []}]
    remit = {"service_date": "20261115", "claim_status": "1", "payer": payer["displayName"],
             "place_of_service": "11", "allowed_cents": 12500, "insurer_paid_cents": 10000,
             "patient_responsibility_cents": 2500, "paid_units": "1", "code": "99213", "modifiers": []}
    prior = {"visit": {"payer_id": payer["stediId"], "source": {"_patient_id": "sample-chart",
                      "billing_provider": {"npi": provider["billing_npi"]}, "location_id": provider["location_id"]},
                      "inputs": {"rendering_provider": {"npi": provider["rendering_npi"]}, "place_of_service": "11"},
                      "result": {"codes": selected, "benefits": {"identity": {"status": "matched", "binding": "synthetic", "match_version": 2},
                                                "network_status": "in_network", "network_source": "clinic_library_contract",
                                                "plan_details": product}}},
             "review": {"selected_ids": ["99213:0"]}}
    return details, policy, payer, product, provider, selected, remit, prior


def test_recent_matched_835_fills_historical_reference_only(monkeypatch):
    details, policy, payer, product, provider, selected, remit, prior = case()
    monkeypatch.setattr(historical.prebooking_identity_store, "financial_cases", lambda *_: [prior])
    refs = historical.scoped_references("primary", details, policy, payer, product, provider, selected,
                                        "2026-12-20", [remit])
    assert len(refs) == 1
    assert refs[0]["unit_allowed_cents"] == 12500
    monkeypatch.setattr("app.insurance.prebooking_public_rates.cached_rates", lambda *_: {})
    rates = []
    source = {"_prebooking_historical_rate_references": refs}
    prebooking_reference_pricing.append_estimation_references(selected, rates, "primary", "2026-12-20", "11",
        source=source, inputs={"payer_id": payer["stediId"]}, product=product)
    assert rates[0]["basis"] == "historical_adjudicated_reference"
    assert rates[0]["allowed_cents"] == 12500
    assert "prior adjudicated allowance" in rates[0]["source_reference"]


@pytest.mark.parametrize("change", ["payer", "product", "provider", "units", "pos", "date", "payment", "ambiguous"])
def test_historical_reference_rejects_noncomparable_financial_records(monkeypatch, change):
    details, policy, payer, product, provider, selected, remit, prior = case()
    prior = deepcopy(prior)
    if change == "payer":
        remit["payer"] = "Other insurer"
    elif change == "product":
        product = {**product, "group_number": "DIFFERENT"}
    elif change == "provider":
        provider["rendering_npi"] = "OTHER"
    elif change == "units":
        selected = [{**selected[0], "units": 2}]
    elif change == "pos":
        remit["place_of_service"] = "10"
    elif change == "date":
        remit["service_date"] = "20260101"
    elif change == "payment":
        remit["patient_responsibility_cents"] = 3000
    monkeypatch.setattr(historical.prebooking_identity_store, "financial_cases", lambda *_: [prior, prior] if change == "ambiguous" else [prior])
    assert historical.scoped_references("primary", details, policy, payer, product, provider, selected,
                                         "2026-12-20", [remit]) == []


def test_matching_recent_rate_precedes_unrelated_payer_benchmark(monkeypatch):
    from app.api.routers import commercial_estimator  # Initialize the commercial router before its linked modules.
    from app.api.routers.commercial_flow import commercial_previsit_rate_fallback as fallback

    details, policy, payer, product, provider, selected, remit, prior = case()
    monkeypatch.setattr(historical.prebooking_identity_store, "financial_cases", lambda *_: [prior])
    refs = historical.scoped_references("primary", details, policy, payer, product, provider, selected,
                                        "2026-12-20", [remit])
    monkeypatch.setattr("app.insurance.prebooking_public_rates.cached_rates", lambda *_: {})
    def reject_unrelated_reference(*args):
        pytest.fail("The comparable historical allowance should take priority.")
    monkeypatch.setattr(fallback, "_attach_temporary_blue_cross_rates", reject_unrelated_reference)
    rates = []
    source = {"prebooking": True, "payer_plan_bound": True, "_prebooking_historical_rate_references": refs}
    inputs = {"service_date": "2026-12-20", "payer_id": payer["stediId"], "place_of_service": "11"}
    fallback.apply_missing_commercial_rates(selected, rates, {"provider_npi_conflict": False}, [],
        {"network_status": "in_network", "plan_details": product}, source, inputs, "primary", payer["displayName"], False)
    assert rates[0]["basis"] == "historical_adjudicated_reference"
    assert rates[0]["allowed_cents"] == 12500
