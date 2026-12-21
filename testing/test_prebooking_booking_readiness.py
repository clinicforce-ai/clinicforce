"""Scheduling prerequisites must remain independent of money collection."""
from copy import deepcopy
from app.insurance import prebooking_booking


def fixture():
    selected = [{"id": "99213:0", "code": "99213", "units": 1}]
    result = {"coverage": {"status": "active_today"}, "network_status": "in_network",
              "collection": {"amount_cents": 0, "basis": "clinic_claim_deferral"},
              "financial_gaps": ["deductible", "clinic_rate"]}
    terms = {"service_coverage_confirmed": True, "active": True,
             "requirements": {kind: {"cleared": True} for kind in ("referral", "authorization")}}
    scope = {"comparison": {"status": "matched", "binding": "synthetic", "match_version": 2},
             "source": {"rendering_provider": {"npi": "1234567893"}, "location_id": "example", "payer_plan_bound": True},
             "priced_rows": {"99213:0": {"benefits": terms}}, "benefits": {}}
    return result, scope, selected


def assess(result, scope, selected, mode="insurance"):
    return prebooking_booking.assess(result, scope, mode, selected, {}, "2026-12-20")


def test_financial_gaps_do_not_block_confirmed_scheduling():
    result, scope, selected = fixture()
    assert assess(result, scope, selected)["status"] == "ready"
    result["network_status"] = "out_of_network"
    assert assess(result, scope, selected)["status"] == "ready"


def test_service_authorization_and_coverage_are_scheduling_prerequisites():
    result, scope, selected = fixture()
    terms = scope["priced_rows"]["99213:0"]["benefits"]
    terms["requirements"]["authorization"] = {"required": "required", "status": "pending"}
    terms["service_coverage_confirmed"] = False
    readiness = assess(result, scope, selected)
    assert readiness["status"] == "verification_required"
    assert any("authorization" in reason for reason in readiness["reasons"])
    assert any("coverage restriction" in reason for reason in readiness["reasons"])


def test_known_advantage_out_of_network_cannot_be_cleared_by_amount():
    result, scope, selected = fixture()
    result.update(medicare_scheduling={"status": "do_not_schedule", "medicare_advantage": {"network_status": "out_of_network"}},
                  collection={"amount_cents": 2500, "basis": "office_copay"})
    assert assess(result, scope, selected)["status"] == "do_not_schedule"


def test_cash_quote_and_member_binding_are_distinct_paths():
    result, scope, selected = fixture()
    result["collection"] = {"amount_cents": 12500, "basis": "clinic_self_pay"}
    assert assess(result, {}, selected, "self_pay")["status"] == "ready"
    assert assess(result, {}, selected)["status"] == "verification_required"


def test_source_bound_published_referral_clearance_resolves_absent_indicator_only():
    result, scope, selected = fixture()
    terms = scope["priced_rows"]["99213:0"]["benefits"]
    terms["requirements"]["referral"] = {"required": "unknown"}
    scope["requirement_evidence"] = {"referral": {"status": "Not required",
        "sources": [{"label": "Verified published plan rule"}]}}
    assert assess(result, scope, selected)["status"] == "ready"
    terms["requirements"]["referral"] = {"required": "required", "status": "pending"}
    assert assess(result, scope, selected)["status"] == "verification_required"
