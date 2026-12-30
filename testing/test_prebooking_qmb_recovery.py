"""Independent synthetic checks for documented Texas QMB evidence and identifier binding."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.insurance import (
    prebooking_protection_identity as protection_identity,
    prebooking_protection_recovery as protection_recovery,
    prebooking_secondary,
    prebooking_state_protection as state,
)

DAY = "2026-12-22"
NPI = "1234567893"
PCN = "123456789"
MBI = "1EG4TE5MK73"
OTHER_MBI = "1EG4TE5MK74"
MA = {"stediId": "UYORK", "primaryPayerId": "61101", "displayName": "Humana"}
TEXAS = {**protection_identity.STATE_PAYER, "transactionSupport": {"eligibilityCheck": "SUPPORTED"}}
PERSON = {"given_name": "Pat", "family_name": "Example", "birth_date": "1950-01-01",
          "relationship": "self", "member_id": PCN}
MA_PERSON = {**PERSON, "member_id": "SYNTHETIC-MA"}


def x12(rows, *, member=PCN, payer="617591011C21P", npi=NPI, name="EXAMPLE*PAT"):
    """Create a complete synthetic Texas 271 using its documented | repetition delimiter."""
    isa = ("ISA*00*          *00*          *ZZ*TESTSEND       *ZZ*TESTRECEIVE    "
           "*261222*1200*|*00501*000000001*0*T*:~")
    assert len(isa) == 106 and isa[82] == "|"
    segments = ["ST*271*0001*005010X279A1", "BHT*0022*11*SYNTHETIC*20261222*1200",
                "HL*1**20*1", f"NM1*PR*2*STATE MEDICAID*****46*{payer}", "HL*2*1*21*1"]
    if npi:
        segments.append(f"NM1*1P*2*EXAMPLE CLINIC*****XX*{npi}")
    segments.extend(["HL*3*2*22*0", f"NM1*IL*1*{name}****MI*{member}", "DMG*D8*19500101", *rows])
    return isa + "~".join(segments + [f"SE*{len(segments) + 1}*0001"]) + "~"


def payload(rows, *, member=PCN, route=TEXAS, raw_payer="617591011C21P", raw_npi=NPI, raw_name="EXAMPLE*PAT"):
    return {"id": "ec_synthetic-qmb", "payerId": route["stediId"],
            "payer": {"identification": raw_payer}, "provider": {"npi": NPI},
            "subscriber": {"memberId": member, "dateOfBirth": PERSON["birth_date"],
                           "name": {"person": {"firstName": "Pat", "lastName": "Example"}}},
            "plans": [{"name": "Texas Medicaid" if route == TEXAS else "Humana Medicare Advantage PPO",
                       "benefits": {"statuses": [{"status": "ACTIVE_COVERAGE",
                           "service": {"system": "STC", "value": "30"}}]}}],
            "x12": x12(rows, member=member, payer=raw_payer, npi=raw_npi, name=raw_name)}


def dates(start="20260101", end="20261231"):
    return [f"DTP*356*D8*{start}", f"DTP*357*D8*{end}"]


def assess(rows, *, source=None, details=PERSON, route=TEXAS, residence=True, verified=True):
    return state.scoped_state_protection(source or payload(rows), details, route, NPI, DAY,
                                         request_date_verified=verified, texas_residence=residence)


@pytest.mark.parametrize("row,messages", [
    ("EB*1*IND*30*MC*140 MCAID QUAL MEDICARE BENE", []),
    ("EB*1*IND*30*MC*MQMB", []),
    ("EB*1*IND*30*QM*QMB", ["MSG*TP24"]),
    ("EB*1*IND*30*QM*MEDICARE COST SHARING", ["MSG*TP24"]),
    ("EB*1*IND*1|98|30*MC*QMB", []),
])
def test_explicit_active_qmb_protects_on_service_date(row, messages):
    rows = [row, "DTP*318*D8*20260115", *dates(), *messages]
    result = assess(rows, residence=False)
    assert result["status"] == "qmb" and result["source"] == "Texas Medicaid"
    assert result["service_date"] == DAY and result["reference"] == "ec_synthetic-qmb"
    assert result["evidence_ids"] and result["verified_at"]


def test_tp24_is_a_complete_token_in_state_type_of_assistance_list():
    row = "EB*1*IND*30*MC*MEDICARE COST SHARING"
    assert assess([row, *dates(), "MSG*TP13, TP24, TA23"])["status"] == "qmb"
    assert assess([row, *dates(), "MSG*TP240, TA23"])["status"] == "unconfirmed"


@pytest.mark.parametrize("label", ["SLMB", "QI-1", "QDWI", "SPECIFIED LOW INCOME MEDICARE BENEFICIARY"])
def test_premium_only_programs_do_not_clear_qmb_on_acute_route(label):
    source = [f"EB*1*IND*30*QM*{label}", *dates()]
    result = assess(source)
    assert result == {"status": "unconfirmed", "source": "Texas Medicaid", "premium_only_evidence": True}


@pytest.mark.parametrize("row", [
    "EB*1*IND*30*QM*MEDICARE COST SHARING",
    "EB*1*IND*30*MC*100 TRADITIONAL MEDICAID",
    "EB*6*IND*30*MC*INACTIVE",
    "EB*1*IND*98*MC*QMB",
    "EB*R*IND*30*MC*QMB",
    "EB*1*IND*30*MC*QMB STATUS UNKNOWN",
    "EB*1*IND*30*MC*QMB STATUS MUST BE VERIFIED",
    "EB*1*IND*30*MC*CALL TO CONFIRM QMB",
])
def test_generic_inactive_or_uncertain_state_data_does_not_establish_qmb(row):
    assert assess([row, *dates()])["status"] == "unconfirmed"


@pytest.mark.parametrize("row", [
    "EB*1*IND*30*MC*QMB STATUS: NO",
    "EB*1*IND*30*MC*NOT A QUALIFIED MEDICARE BENEFICIARY",
])
def test_explicit_active_non_qmb_requires_verified_texas_residence(row):
    source = [row, *dates()]
    assert assess(source)["status"] == "not_qmb"
    assert assess(source, residence=False)["status"] == "unconfirmed"


def test_positive_conflict_wins_but_incomplete_program_never_clears():
    negative = ["EB*1*IND*30*MC*QMB STATUS: NO", *dates()]
    assert assess([*negative, "EB*1*IND*30*MC*QMB", *dates()])["status"] == "qmb"
    assert assess([*negative, "EB*1*IND*30*QM*MEDICARE COST SHARING", *dates()])["status"] == "unconfirmed"


@pytest.mark.parametrize("period", [
    ["DTP*318*D8*20261222"],
    dates("20250101", "20251231"),
    dates("20270101", "20271231"),
    dates("20261225", "20261201"),
    ["DTP*356*D8*20261301", "DTP*357*D8*20261231"],
    ["DTP*356*D8*20260101", "DTP*356*D8*20261201", "DTP*357*D8*20261231"],
])
def test_qmb_requires_the_actual_program_period_not_added_date(period):
    assert assess(["EB*1*IND*30*MC*QMB", *period])["status"] == "unconfirmed"


def test_program_dates_include_exact_service_day_boundaries():
    assert assess(["EB*1*IND*30*MC*QMB", *dates("20261222", "20261222")])["status"] == "qmb"


def test_qmb_message_from_a_related_entity_is_not_program_evidence():
    program = ["EB*1*IND*30*MC*TRADITIONAL MEDICAID", *dates(), "LS*2120",
               "NM1*PR*2*OTHER PAYER", "MSG*TP24", "LE*2120"]
    assert assess(program)["status"] == "unconfirmed"


@pytest.mark.parametrize("bad", ["route", "structured_provider", "raw_provider", "raw_patient", "structured_patient",
                                  "date", "member", "raw_rejection", "incomplete", "missing_check_id"])
def test_state_source_must_match_request_identity_route_and_date(bad):
    rows = ["EB*1*IND*30*MC*QMB", *dates()]
    result = payload(rows)
    details, route, verified = PERSON.copy(), TEXAS, True
    if bad == "route":
        route = {**TEXAS, "stediId": "JAKSP", "primaryPayerId": "10186"}
    elif bad == "structured_provider":
        result["provider"]["npi"] = "1111111111"
    elif bad == "raw_provider":
        result["x12"] = x12(rows, npi="1111111111")
    elif bad == "raw_patient":
        result["x12"] = x12(rows, name="OTHER*PAT")
    elif bad == "structured_patient":
        result["subscriber"]["name"]["person"]["lastName"] = "Other"
    elif bad == "date":
        verified = False
    elif bad == "member":
        details["member_id"] = "999999999"
    elif bad == "raw_rejection":
        result["x12"] = x12([*rows, "AAA*N**72*C"])
    elif bad == "incomplete":
        result["x12"] = result["x12"].rsplit("SE*", 1)[0]
    elif bad == "missing_check_id":
        result.pop("id")
    assert assess([], source=result, details=details, route=route, verified=verified)["status"] == "unconfirmed"


@pytest.mark.parametrize("value,expected", [
    ("123456789", PCN), ("123-456-789", PCN), ("12345678", None), ("1234567890", None),
    (MBI, None), ("H123456789", None), ("", None), (None, None),
])
def test_texas_pcn_shape_never_accepts_medicare_or_commercial_identifiers(value, expected):
    assert protection_identity.state_pcn(value) == expected


def chart_row(member, name, *, chart="bound-chart", subscriber_birth_date=PERSON["birth_date"]):
    return {**PERSON, "member_id": member, "insurer_text": name,
            "subscriber_given_name": PERSON["given_name"], "subscriber_family_name": PERSON["family_name"],
            "subscriber_birth_date": subscriber_birth_date,
            "service_date": DAY, "source": {"_patient_id": chart, "coverage_id": "bound-policy"}}


def test_other_chart_identifiers_need_same_bound_patient_same_chart_and_separate_policy():
    registered = chart_row(MA_PERSON["member_id"], "Humana")
    registered["other_policies"] = [chart_row(MBI, "Medicare Part B"), chart_row(PCN, "Texas Medicaid - Acute"),
        chart_row(OTHER_MBI, "Medicare Part B", chart="unrelated-chart"),
        {**chart_row("999999999", "Texas Medicaid"), "subscriber_birth_date": "1951-01-01"},
        chart_row("888888888", "Texas CHIP")]
    assert protection_identity.chart_identifiers(registered, MA_PERSON, DAY) == ({MBI}, {PCN})
    assert protection_identity.chart_identifiers(registered, MA_PERSON, "2026-12-23") == (set(), set())
    assert protection_identity.chart_identifiers(registered, {**MA_PERSON, "member_id": "OTHER"}, DAY) == (set(), set())


def ma_payload(*, raw_mbi=MBI, structured_mbi=None, raw_name="EXAMPLE*PAT"):
    rows = ["EB*1*IND*30*PR*HUMANA MEDICARE ADVANTAGE PPO"]
    if raw_mbi:
        rows.append(f"REF*F6*{raw_mbi}")
    source = payload(rows, member=MA_PERSON["member_id"], route=MA, raw_payer=MA["stediId"], raw_name=raw_name)
    if structured_mbi:
        source["subscriber"]["additionalInformation"] = {"mbi": structured_mbi}
    return source


def test_raw_mbi_recovers_only_the_verified_self_subscriber():
    source = ma_payload()
    assert prebooking_secondary.medicare_member_identifiers(source, MA_PERSON) == {MBI}
    source = ma_payload(raw_name="OTHER*PAT")
    assert prebooking_secondary.medicare_member_identifiers(source, MA_PERSON) == set()


def test_raw_and_structured_mbi_disagreement_is_not_silently_selected():
    source = ma_payload(structured_mbi=OTHER_MBI)
    assert prebooking_secondary.medicare_member_identifiers(source, MA_PERSON) == {MBI, OTHER_MBI}
    assert prebooking_secondary.medicare_member_identifier(source, MA_PERSON) is None


def test_raw_identity_conflict_cannot_authorize_structured_mbi():
    source = ma_payload(raw_name="OTHER*PAT", structured_mbi=MBI)
    assert prebooking_secondary.medicare_member_identifiers(source, MA_PERSON) == set()


def test_mbi_inside_other_payer_loop_is_not_the_patient_identifier():
    source = ma_payload(raw_mbi=None)
    source["x12"] = x12(["EB*R*IND*30*OT*OTHER PAYER", "LS*2120", "NM1*PR*2*OTHER PAYER",
                         f"REF*F6*{MBI}", "LE*2120"], member=MA_PERSON["member_id"], payer=MA["stediId"])
    assert prebooking_secondary.medicare_member_identifiers(source, MA_PERSON) == set()


def test_recovery_state_positive_only_after_exact_current_hets_unconfirmed(monkeypatch):
    source = ma_payload()
    registered = chart_row(MA_PERSON["member_id"], "Humana")
    registered["other_policies"] = [chart_row(PCN, "Texas Medicaid - Acute")]
    monkeypatch.setattr(protection_identity, "retained_identifiers", lambda *_: (set(), set()))
    hets = AsyncMock(return_value={"status": "unconfirmed"})
    verify = AsyncMock(return_value={"status": "qmb", "source": "Texas Medicaid"})
    monkeypatch.setattr(prebooking_secondary, "verify_medicare_protection", hets)
    monkeypatch.setattr(state, "verify", verify)
    result, _ = asyncio.run(protection_recovery.verify(SimpleNamespace(), "practice", MA, source, MA_PERSON, registered,
        {"billing_npi": NPI}, DAY, DAY, [], {}, portal=False))
    assert result["status"] == "qmb"
    assert hets.await_args.kwargs["verified_member"] == MBI
    assert verify.await_args.args[-1] == PCN


def test_recovery_never_submits_state_lookup_when_pcns_conflict(monkeypatch):
    source = ma_payload(raw_mbi=None)
    registered = chart_row(MA_PERSON["member_id"], "Humana")
    registered["other_policies"] = [chart_row(PCN, "Texas Medicaid"), chart_row("999999999", "Texas Medicaid")]
    monkeypatch.setattr(protection_identity, "retained_identifiers", lambda *_: (set(), set()))
    monkeypatch.setattr(protection_identity, "manager_mbis", AsyncMock(return_value=set()))
    verify = AsyncMock()
    monkeypatch.setattr(state, "verify", verify)
    monkeypatch.setattr(protection_recovery.prebooking_claim_evidence, "qmb_history", AsyncMock(return_value={"status": "unconfirmed"}))
    diagnostics = {}
    result, _ = asyncio.run(protection_recovery.verify(SimpleNamespace(), "practice", MA, source, MA_PERSON, registered,
        {"billing_npi": NPI}, DAY, DAY, [], diagnostics, portal=False))
    assert result is None and diagnostics["texas_medicaid_protection"] == "pcn_conflict"
    verify.assert_not_awaited()


def test_retained_identifiers_require_owned_checksum_and_exact_cross_policy_chart_request(monkeypatch):
    registered = chart_row(MA_PERSON["member_id"], "Humana")
    store = protection_identity.prebooking_identity_store
    object_store = protection_identity.object_store
    same_row = {"practice_id": "practice", "id": "saved-ma", "object_key": "ma", "digest": "ma-digest"}
    state_row = {"practice_id": "practice", "id": "saved-state", "object_key": "state", "digest": "state-digest",
                 "chart": "bound-chart", "original_member": PCN, "original_dob": PERSON["birth_date"],
                 "original_first": "Pat", "original_last": "Example", "original_provider": NPI,
                 "original_payer": TEXAS["stediId"]}
    alternate_rows = [state_row,
        {**state_row, "id": "wrong-chart", "chart": "different-chart", "original_member": "222222222"},
        {**state_row, "id": "wrong-provider", "original_provider": "1111111111"},
        {**state_row, "id": "changed-name", "original_last": "Other"},
        {**state_row, "id": "wrong-payer", "original_payer": "JAKSP"},
        {**state_row, "id": "not-owned", "object_key": "outside"}]
    monkeypatch.setattr(store, "historical_responses", lambda *_: [same_row])
    monkeypatch.setattr(store, "historical_birth_responses", lambda *_: alternate_rows)
    monkeypatch.setattr(object_store, "owns_staff_document", lambda key, *_: key != "outside")
    sources = {"ma": ma_payload(), "state": payload(["EB*1*IND*30*MC*MEDICAID", *dates()])}
    monkeypatch.setattr(object_store, "verified_json", lambda key, digest: deepcopy(sources.get(key))
                        if digest == f"{key}-digest" else None)
    assert protection_identity.retained_identifiers("practice", MA_PERSON, MA, registered) == ({MBI}, {PCN})
    assert protection_identity.retained_identifiers("practice", MA_PERSON, MA, {}) == ({MBI}, set())


def test_manager_mbi_recovery_uses_the_original_provider_route_patient_and_complete_pages():
    requested = {"payerId": MA["stediId"], "provider": {"npi": NPI},
                 "subscriber": {"memberId": MA_PERSON["member_id"], "dateOfBirth": PERSON["birth_date"],
                                "name": {"person": {"firstName": "Pat", "lastName": "Example"}}}}
    good = "ec_good"
    wrong = "ec_wrong"
    reply = {**ma_payload(), "id": good}
    seen = []
    def transport(request):
        seen.append((request.method, request.url.path))
        assert request.method == "GET"
        if request.url.path.endswith("eligibility-checks"):
            return httpx.Response(200, json={"items": [
                {"id": good, "provider": {"npi": NPI}, "subscriberMemberId": MA_PERSON["member_id"]},
                {"id": wrong, "provider": {"npi": "1111111111"}, "subscriberMemberId": MA_PERSON["member_id"]}]})
        if request.url.path.endswith(f"/{good}/v4/request"):
            return httpx.Response(200, json={"document": requested})
        if request.url.path.endswith(f"/{good}/v4/response"):
            return httpx.Response(200, json={"document": reply})
        raise AssertionError("Unexpected receipt read")
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=httpx.MockTransport(transport))
    assert asyncio.run(protection_identity.manager_mbis(client, MA_PERSON, MA, {"billing_npi": NPI})) == {MBI}
    assert len(seen) == 3


def test_manager_mbi_recovery_does_not_select_partial_directory_pages():
    def transport(request):
        assert request.method == "GET"
        return httpx.Response(200, json={"items": [], "nextPageToken": "repeated"})
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=httpx.MockTransport(transport))
    assert asyncio.run(protection_identity.manager_mbis(client, MA_PERSON, MA, {"billing_npi": NPI})) is None


@pytest.mark.parametrize("retained_status,expected,submit", [("history_unavailable", "unconfirmed", False),
    ("exact", "qmb", False), ("empty", "qmb", True)])
def test_state_verification_reuses_exact_date_bound_receipt_and_only_queries_known_pcn(monkeypatch, retained_status, expected, submit):
    source = payload(["EB*1*IND*30*MC*QMB", *dates()])
    receipts = {"history_unavailable": None, "exact": [source], "empty": []}
    search = AsyncMock(return_value=TEXAS)
    retained = AsyncMock(return_value=receipts[retained_status])
    general = AsyncMock(return_value=({"npi": NPI}, {"outcome": "complete", "payload": source}))
    monkeypatch.setattr(state.stedi_payers, "search_payer", search)
    monkeypatch.setattr(state.prebooking_transaction_lookup, "retained_exact", retained)
    monkeypatch.setattr(state.prebooking_recovery, "general_check", general)
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=None)
    ids = []
    result = asyncio.run(state.verify(client, MA_PERSON, {"billing_npi": NPI}, DAY, DAY, ids, PCN, texas_residence=True))
    assert result["status"] == expected
    request = retained.await_args.args[1]
    assert request["subscriber"]["memberId"] == PCN and request["provider"]["npi"] == NPI
    assert request["encounter"]["dates"]["service"]["start"] == DAY
    assert request["payerId"] == "MHBFC"
    assert bool(general.await_count) is submit
    if submit:
        assert general.await_args.args[1]["member_id"] == PCN
    if retained_status == "exact":
        assert ids == [source["id"]]


def test_state_verification_never_routes_a_mbi_as_medicaid_id(monkeypatch):
    search = AsyncMock()
    monkeypatch.setattr(state.stedi_payers, "search_payer", search)
    client = SimpleNamespace(settings=SimpleNamespace(api_key="synthetic"), transport=None)
    assert asyncio.run(state.verify(client, MA_PERSON, {"billing_npi": NPI}, DAY, DAY, [], MBI, texas_residence=True)) is None
    search.assert_not_awaited()


@pytest.mark.parametrize("service_date,claim_status,remark,qualifier,expected", [
    (DAY, "1", "N781", "HE", "qmb"), (DAY, "2", "N782", "HE", "qmb"), (DAY, "3", "N783", "HE", "qmb"),
    ("2026-11-22", "1", "N781", "HE", "historical_qmb_reported"), (DAY, "22", "N781", "HE", "historical_qmb_reported"),
    (DAY, "1", "N781", "ZZ", "complete"), (DAY, "1", "N784", "HE", "complete"),
])
def test_qmb_remittance_requires_bound_chart_same_service_date_and_actual_qmb_remark(monkeypatch, service_date, claim_status, remark, qualifier, expected):
    from app.insurance import prebooking_claim_evidence, stedi_financial
    registered = chart_row(MA_PERSON["member_id"], "Humana")
    claim_id, tin, tx = "synthetic-claim", "123456789", "synthetic-transaction"
    person = {"memberId": MA_PERSON["member_id"], "firstName": "Pat", "lastName": "Example"}
    era = {"meta": {"applicationMode": "production"}, "transactions": [{"payee": {"npi": NPI,
        "federalTaxPayersIdentificationNumber": tin}, "detailInfo": [{"paymentInfo": [{"patientName": person,
        "claimPaymentInfo": {"patientControlNumber": claim_id, "claimStatusCode": claim_status},
        "serviceLines": [{"serviceDate": service_date, "servicePaymentInformation": {"adjudicatedProcedureCode": "99213"},
            "healthCareCheckRemarkCodes": [{"codeListQualifierCode": qualifier, "remarkCode": remark}]}]}]}]}]}
    monkeypatch.setattr(prebooking_claim_evidence.ecw_backend, "fetch_claim_identifiers", AsyncMock(return_value=[claim_id]))
    async def remittance_read(practice, scope, **kwargs):
        assert practice == "practice" and scope["claim_identifiers"] == [claim_id]
        return {"status": "complete", "lines": stedi_financial.patient_lines(era, scope, tx, DAY)}
    monkeypatch.setattr(stedi_financial, "fetch_patient_financials", remittance_read)
    result = asyncio.run(prebooking_claim_evidence.qmb_history("practice", MA_PERSON, registered, {"billing_npi": NPI, "tin": tin}, DAY))
    assert result["status"] == expected
    if expected == "qmb":
        assert result["evidence_ids"] == [remark] and result["service_date"] == DAY and result["reference"] == tx
    else:
        assert result["current_protection_verified"] is False


def test_qmb_remittance_never_queries_an_unbound_chart(monkeypatch):
    from app.insurance import prebooking_claim_evidence
    read = AsyncMock()
    monkeypatch.setattr(prebooking_claim_evidence.stedi_financial, "fetch_patient_financials", read)
    result = asyncio.run(prebooking_claim_evidence.qmb_history("practice", MA_PERSON, {}, {"billing_npi": NPI}, DAY))
    assert result["status"] == "claim_identifiers_unavailable"
    read.assert_not_awaited()


@pytest.mark.parametrize("mode,expected,posts", [
    ("missing_enrollment", None, 0), ("history_unavailable", None, 0),
    ("retained", "not_qmb", 0), ("protected", "qmb", 1),
    ("complete", "not_qmb", 1), ("bad_identity", None, 1), ("conflict", None, 0),
    ("missing_trace", None, 0), ("past_visit", None, 0),
])
@pytest.mark.parametrize("mismatched", [False, True])
def test_ma_no_ssn_lookup_only_supplies_current_protection(monkeypatch, mode, expected, posts, mismatched):
    from app.insurance import prebooking_bootstrap, stedi, stedi_payers

    source = ma_payload(raw_mbi=None)
    source["subscriber"]["address"] = {"state": "TX"}
    if mismatched:
        source["subscriber"]["dates"] = {"service": {"start": "2026-12-21"}}
    client = stedi.Client(stedi.Settings("production", "synthetic"),
                          forwarded_for=None if mode == "missing_trace" else "synthetic")
    context = {"billing_npi": NPI, "organization_name": "Example Clinic"}
    cms = {"stediId": "CMS", "primaryPayerId": "CMS"}
    lookup = {"stediId": "APSMC", "primaryPayerId": "MBILUNOSSN"}
    monkeypatch.setattr(prebooking_bootstrap, "today", lambda: "2026-12-23" if mode == "past_visit" else DAY)
    monkeypatch.setattr(stedi_payers, "search_payer", AsyncMock(side_effect=[lookup, cms]))
    monkeypatch.setattr(stedi_payers, "eligibility_enrollment", AsyncMock(
        return_value={"status": "MISSING" if mode == "missing_enrollment" else "LIVE"}))
    response = payload(["EB*1*IND*30*MB", "DTP*472*D8*20261222"], route=cms, member=MBI, raw_payer="CMS")
    response["plans"][0]["name"] = "Medicare Part B"
    response["plans"][0]["benefits"]["statuses"][0]["insuranceTypeCode"] = "MB"
    response["subscriber"]["dates"] = {"service": {"start": DAY}}
    if mode == "bad_identity":
        response["subscriber"]["dateOfBirth"] = "1951-01-01"
    if mode == "protected":
        response["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{"insuranceTypeCode": "QM",
            "dates": {"coordinationOfBenefits": {"start": DAY, "end": DAY}}}]
    history = {"retained": [response], "history_unavailable": None,
               "conflict": [response, {**response, "subscriber": {**response["subscriber"], "memberId": OTHER_MBI}}]}
    monkeypatch.setattr(protection_identity, "lookup_receipts", AsyncMock(return_value=history.get(mode, [])))
    post = AsyncMock(return_value={"outcome": "complete", "payload": response})
    monkeypatch.setattr(client, "check", post)
    diagnostics = {}
    proof = asyncio.run(protection_recovery._lookup_protection(client, source, MA_PERSON, context, DAY, [], diagnostics))
    assert (proof or {}).get("status") == expected
    assert post.await_count == posts
    assert source["subscriber"]["memberId"] == MA_PERSON["member_id"]
    if posts:
        request = post.await_args.args[0]
        assert request["tradingPartnerServiceId"] == "MBILUNOSSN"
        assert request["encounter"]["dateOfService"] == DAY.replace("-", "")
        assert "memberId" not in request["subscriber"]
    if mode == "missing_enrollment":
        assert diagnostics["mbi_lookup"] == "lookup_enrollment_required"


def test_medicare_protection_tool_is_available_even_without_a_returned_mbi():
    from app.insurance import prebooking_financial_tools
    source = ma_payload(raw_mbi=None)
    assert prebooking_secondary.medicare_member_identifiers(source, MA_PERSON) == set()
    common = ({"billing_protection"}, {"billing_npi": NPI}, False, source, MA, MA_PERSON, {})
    available = prebooking_financial_tools.available_inquiries(*common, {"inspect_raw_271"}, True, [], [])
    assert "check_medicare_protection" in available
    assert "check_medicare_protection" in prebooking_financial_tools.available_inquiries(*common, set(), False, [], [])
    assert "check_medicare_protection" not in prebooking_financial_tools.available_inquiries(
        {"billing_protection"}, {"billing_npi": NPI}, True, source, MA, MA_PERSON, {}, {"inspect_raw_271"}, True, [], [])
    ordinary = deepcopy(source)
    ordinary["plans"][0]["name"] = "Commercial PPO"
    assert "check_medicare_protection" not in prebooking_financial_tools.available_inquiries(
        {"billing_protection"}, {"billing_npi": NPI}, False, ordinary, MA, MA_PERSON, {}, {"inspect_raw_271"}, True, [], [])


@pytest.mark.parametrize("state_code,gaps,expected_tmhp", [
    ("TX", ["billing_protection"], True), ("tx", ["billing_protection"], True),
    ("FL", ["billing_protection"], False), (None, ["billing_protection"], False),
    ("TX", ["billing_protection", "cost_sharing"], False),
])
def test_tmhp_contact_is_reserved_for_verified_texas_sole_billing_protection_gap(state_code, gaps, expected_tmhp):
    from app.insurance import prebooking_payer_call
    result = {"payer": "Humana", "collection": {"amount_cents": 0, "decision": "deferred"},
              "financial_gaps": gaps, "patient_address": {"state": state_code}, "estimate_status": "needs_review"}
    payer = {**MA, "contacts": [{"phoneNumber": "800-555-0100"}]}
    guidance = prebooking_payer_call.guidance(result, payer, [{"code": "99213", "units": 1}], DAY)
    assert (guidance["phone"] == "800-925-9126") is expected_tmhp
    if expected_tmhp:
        assert guidance["source"] == "https://www.tmhp.com/contact"
        assert any("QMB or MQMB" in question and "PCN" in question for question in guidance["questions"])


@pytest.mark.parametrize("status,day,expected", [
    ("qmb", DAY, "qmb"), ("not_qmb", DAY, "not_qmb"), ("not_qmb", "2026-12-21", "unconfirmed"),
])
def test_wrong_ma_date_keeps_protection_independent(monkeypatch, status, day, expected):
    from app.insurance import prebooking

    source = ma_payload(raw_mbi=None)
    source["subscriber"]["dates"] = {"service": {"start": "2026-12-21"}}
    result = {"coverage": prebooking.evaluate(source, MA_PERSON, DAY), "check_ids": []}
    verify = AsyncMock(return_value=({"status": status, "service_date": day, "evidence_ids": ["bound"]}, {}))
    monkeypatch.setattr(protection_recovery, "verify", verify)
    asyncio.run(protection_recovery.check_date_mismatch(result, object(), "practice", MA, {"npi": NPI},
        {"outcome": "complete", "payload": source}, MA_PERSON, {}, {"billing_npi": NPI}, DAY))
    assert verify.await_args.args[7:9] == (DAY, DAY)
    assert result["benefit_review"]["date_mismatch_protection"]["status"] == expected
    assert bool(result.get("qmb_protected")) == (expected == "qmb")
    assert result["coverage"]["status"] == "needs_review"
    assert result["collection_blocker"]
    assert source["subscriber"]["dates"]["service"]["start"] == "2026-12-21"


@pytest.mark.parametrize("condition", ["other_patient", "other_provider", "other_payer", "uncertain", "aaa", "raw_conflict", "commercial"])
def test_mismatch_does_not_open_unbound_protection_search(monkeypatch, condition):
    source = ma_payload(raw_mbi=None, raw_name="OTHER*PAT" if condition == "raw_conflict" else "EXAMPLE*PAT")
    source["subscriber"]["dates"] = {"service": {"start": "2026-12-21"}}
    reply = {"outcome": "complete", "payload": source}
    if condition == "other_patient":
        source["subscriber"]["memberId"] = "OTHER"
    elif condition == "other_provider":
        source["provider"]["npi"] = "OTHER"
    elif condition == "other_payer":
        source["payerId"] = "OTHER"
    elif condition == "uncertain":
        reply["submission_state"] = "uncertain"
    elif condition == "aaa":
        source["errors"] = [{"code": "72"}]
    elif condition == "commercial":
        source["plans"][0]["name"] = "Commercial PPO"
    verify = AsyncMock()
    monkeypatch.setattr(protection_recovery, "verify", verify)
    asyncio.run(protection_recovery.check_date_mismatch({}, object(), "practice", MA, {"npi": NPI},
        reply, MA_PERSON, {}, {"billing_npi": NPI}, DAY))
    verify.assert_not_awaited()


def test_undisputed_qmb_period_blocks_collection_without_a_second_inquiry(monkeypatch):
    source = ma_payload(raw_mbi=None)
    source["subscriber"]["dates"] = {"service": {"start": "2026-12-21"}}
    source["plans"][0]["benefits"]["otherOrAdditionalPayer"] = [{
        "insuranceTypeCode": "QM", "dates": {"coordinationOfBenefits": {"start": DAY, "end": DAY}}}]
    verify = AsyncMock()
    monkeypatch.setattr(protection_recovery, "verify", verify)
    base = {"coverage": {"status": "needs_review"}, "check_ids": []}
    asyncio.run(protection_recovery.check_date_mismatch(base, object(), "practice", MA, {"npi": NPI},
        {"outcome": "complete", "payload": source}, MA_PERSON, {}, {"billing_npi": NPI}, DAY))
    assert base["qmb_protected"]
    assert base["benefit_review"]["date_mismatch_protection"]["status"] == "qmb"
    verify.assert_not_awaited()
