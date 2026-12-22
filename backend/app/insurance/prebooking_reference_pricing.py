"""Approved planning prices and refundable deposit references for pre-booking."""

from __future__ import annotations

import re

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError

from app.insurance import commercial, identity, medicare_fees, network_participation, prebooking_cash
from app.logs.collection_audit import collection_event

_APPROVED_LINE_BASES = {
    "clinic_contract", "payer_fee_schedule", "aetna_fee_schedule", "prior_contract_reference",
    "bcbstx_rate_fallback", "medicare_fee_schedule", "payer_out_of_network",
    "medicare_fee_benchmark", "clinic_cash_schedule_reference", "tic_published_reference",
    "bcbstx_published_reference", "historical_adjudicated_reference",
}


def blue_cross_reference_basis(row: dict, pos: str, day: str) -> str | None:
    """Accept the existing approved Library or scoped public fee references."""
    from app.api.routers.commercial_flow.commercial_previsit_rate_reference import (
        BCBSTX_2026_OTHER_CODES, BCBSTX_2026_OTHER_CODES_SOURCE)

    source = str(row.get("source_reference") or "")
    if source.startswith("library:"):
        return "bcbstx_rate_fallback"
    if (source == BCBSTX_2026_OTHER_CODES_SOURCE and pos == "11"
            and "2026-05-01" <= day <= "2026-12-31" and not row.get("modifiers")
            and row.get("code") in BCBSTX_2026_OTHER_CODES
            and row.get("unit_reference_cents") == BCBSTX_2026_OTHER_CODES[row["code"]]):
        return "bcbstx_published_reference"
    return None


def _read_reference(source, lookup, *args, **kwargs):
    try:
        return lookup(*args, **kwargs)
    except (DatabaseError, BotoCoreError, ClientError, commercial.CommercialError,
            RuntimeError, ValueError, KeyError, TypeError, OSError):
        collection_event("prebooking_recovery_attempt", stage="prebooking", source=source, outcome="source_unavailable")
        return None


def total_for_verified_coverage(selected: list[dict], priced_rows: dict, benefits: dict, verified: bool) -> int | None:
    """Sum complete approved fee references independently of patient cost sharing."""
    from app.insurance.prebooking_evidence import ESTIMATION_REFERENCE_BASES

    if (not verified or benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or any(benefits.get(key) for key in ("source_errors", "coverage_status_conflict", "coverage_dates_invalid", "historical_only"))
            or not selected or len(selected) != len(priced_rows)
            or {line["id"] for line in selected} != set(priced_rows)
            or not any(row.get("allowed_basis") in ESTIMATION_REFERENCE_BASES for row in priced_rows.values())):
        return None
    total = 0
    for line in selected:
        row = priced_rows[line["id"]]
        amount, unit, units = row.get("allowed_cents"), row.get("unit_allowed_cents"), line.get("units")
        terms = row.get("benefits") or {}
        if (terms.get("service_noncovered_public") is True or terms.get("service_coverage_confirmed") is False
                or row.get("id") != line["id"] or row.get("code") != line.get("code")
                or type(units) is not int or units <= 0 or type(row.get("units")) is not int or row["units"] != units
                or (row.get("modifiers") or []) != (line.get("modifiers") or [])
                or row.get("allowed_basis") not in _APPROVED_LINE_BASES
                or (row.get("rate_resolution") or {}).get("status") != "RESOLVED"
                or not isinstance(row.get("rate_source"), str) or not row["rate_source"].strip()
                or type(amount) is not int or type(unit) is not int or unit < 0 or amount != unit * units):
            return None
        total += amount
    return total


def references(result: dict, practice_id: str, day: str, selected: list[dict]) -> tuple[list[dict], bool]:
    """Resolve comparable fees without repurposing them as a payer allowance."""
    scoped = result.get("_pricing_scope") or {}
    matches = {}
    selected_by_id = {line["id"]: line for line in selected}
    for line_id, price in (scoped.get("priced_rows") or {}).items():
        line = selected_by_id.get(line_id)
        if line is None:
            continue
        if price.get("allowed_basis") == "bcbstx_published_reference":
            # The public schedule remains a reference even when returned from
            # the price calculator rather than the fallback reader itself.
            published = {"code": price.get("code"), "modifiers": price.get("modifiers"),
                         "unit_reference_cents": price.get("unit_allowed_cents"),
                         "source_reference": price.get("rate_source")}
            if (price.get("code") != line["code"] or price.get("units") != line["units"]
                    or (price.get("modifiers") or []) != (line.get("modifiers") or [])
                    or blue_cross_reference_basis(published, result.get("place_of_service") or "", day) != "bcbstx_published_reference"
                    or price.get("allowed_cents") != price["unit_allowed_cents"] * line["units"]):
                continue
        if (price.get("allowed_basis") in _APPROVED_LINE_BASES
                and (price.get("rate_resolution") or {}).get("status") == "RESOLVED"
                and type(price.get("allowed_cents")) is int and price.get("rate_source")):
            matches[line_id] = (price["allowed_cents"], price["allowed_basis"], price["rate_source"])
    missing = [line for line in selected if line["id"] not in matches]
    if missing and scoped.get("inputs"):
        inputs = scoped["inputs"]
        from app.api.routers.commercial_flow.commercial_previsit_rate_reference import _attach_temporary_blue_cross_rates

        data = {"codes": missing}
        _read_reference("bcbstx_reference", _attach_temporary_blue_cross_rates,
                        data, practice_id, inputs, scoped["source"], result["payer"])
        temporary = data.get("temporary_rate_reference") or {}
        if temporary.get("reference_place_of_service") == inputs.get("place_of_service"):
            for fee in temporary.get("lines") or []:
                if basis := blue_cross_reference_basis(fee, inputs.get("place_of_service"), day):
                    matches[fee["id"]] = (fee["unit_reference_cents"] * fee["units"],
                                          basis, fee["source_reference"])
    if network_participation.is_nmct_practice(practice_id):
        for line in selected:
            if line["id"] in matches:
                continue
            if fee := _read_reference("medicare_benchmark", medicare_fees.benchmark, line["code"],
                                      line.get("modifiers") or [], day, result.get("place_of_service")):
                matches[line["id"]] = (fee["allowed_cents"] * line["units"], "medicare_fee_benchmark",
                                       fee["source_reference"])
    unpriced = [line for line in selected if line["id"] not in matches]
    # A complete approved cash package may cover several selected lines together.
    reference_lines = []
    if unpriced and (cash := _read_reference("word_cash_schedule", prebooking_cash.quote,
                                             practice_id, day, unpriced, include_items=True, reference=True)):
        reference_lines = [{**item, "basis": "clinic_cash_schedule", "source": cash["source"]}
                           for item in cash["items"] if item["amount_cents"] > 0]
        unpriced = []
    figures = [{"code": line["code"], "units": line["units"],
                "amount_cents": quote[0], "basis": quote[1], "source": quote[2]}
               for line in selected if (quote := matches.get(line["id"]))]
    return [*figures, *reference_lines], not unpriced


def _no_financial_receipts(payload: dict, provider_npi: str) -> bool:
    """Absence of normalized terms alone cannot prove a no-values response."""
    from app.insurance import prebooking_271
    from app.insurance.stedi_benefits.fields import _benefit_notes, _stedi_entries

    replies = [payload, *(payload.get("_service_payloads") or {}).values(),
               *(payload.get("_procedure_payloads") or {}).values()]
    for reply in replies:
        segments, _, _ = prebooking_271._segments(reply.get("x12"))
        if prebooking_271.raw_provider_npis(reply) != {provider_npi}:
            _deposit_rejected("raw_provider_unbound")
            return False
        if commercial.eligibility_errors(reply) or prebooking_271.rejection_rows(reply):
            _deposit_rejected("payer_rejection")
            return False
        if not any(segment[:2] == ["EB", "1"] for segment in segments):
            _deposit_rejected("raw_active_status_missing")
            return False
        if any(segment[0] == "EB" and len(segment) > 1
                and segment[1] in {"A", "B", "C", "D", "F", "G", "I", "R", "6"} for segment in segments):
            _deposit_rejected("financial_or_adverse_raw_row")
            return False
        rows = _stedi_entries(reply)
        if any(row.get("code") in {"A", "B", "C", "D", "F", "G", "I", "R", "6"}
               or row.get("status") in {"INACTIVE", "EXPIRED", "NON_COVERED"}
               for row in rows):
            _deposit_rejected("financial_or_adverse_structured_row")
            return False
        notes = [note for row in rows for note in _benefit_notes([row.get("messages"), row.get("additionalInformation")])]
        notes.extend(" ".join(segment[1:]) for segment in segments if segment[0] == "MSG")
        # A generic active or contact row can carry a restriction in text
        # even if there are no financial segments. It cannot authorize a
        # no-values clinic advance when the provider or service is excluded.
        adverse = re.compile(r"\b(?:provider(?: ID you entered)? is (?:not participating|not in[- ]network|nonparticipating|out[- ]of[- ]network)|"
                             r"(?:prior authorization|referral) (?:is )?required|"
                             r"(?:services?|procedure|visit) (?:is |are )?not covered|"
                             r"balance billing (?:is )?(?:prohibited|not permitted)|"
                             r"(?:member|patient) (?:has|reports) (?:secondary coverage|other medical insurance))\b", re.I)
        if (any(adverse.search(note) for note in notes)
                or any(segment[0] == "EB" and len(segment) > 11 and segment[11] == "Y" for segment in segments)
                or any(str(row.get("authOrCertIndicator") or row.get("priorAuthIndicator") or "").upper()
                       in {"Y", "YES", "REQUIRED"} for row in rows)):
            _deposit_rejected("explicit_adverse_requirement_or_participation")
            return False
    return True


def _deposit_rejected(reason: str) -> None:
    collection_event("prebooking_evidence_rejected", stage="financial_evidence", source="cigna_no_value_policy",
                     outcome="rejected", reason_code=reason)


def no_value_reply_disqualifies(reply: dict, provider_npi: str) -> bool:
    """Keep completed but unmerged inquiry evidence from enabling a deposit."""
    return not _no_financial_receipts(reply, provider_npi)


def cigna_no_value_deposit(result: dict, practice_id: str, payer: dict, day: str, selected: list[dict],
                           payload: dict | None, recovery: dict) -> dict | None:
    """Build the clinic-approved missing-values fee reference for policy review."""
    from app.insurance import prebooking_collection
    from app.insurance.collection.refundable_advance import eligible_amount
    from app.api.routers.commercial_flow.commercial_previsit_rate_reference import _attach_temporary_blue_cross_rates

    scoped = result.get("_pricing_scope") or {}
    inputs, source = scoped.get("inputs") or {}, scoped.get("source") or {}
    benefits, comparison = scoped.get("benefits") or {}, scoped.get("comparison") or {}
    review = scoped.get("review") or {}
    rows = list((scoped.get("priced_rows") or {}).values())
    pos = inputs.get("place_of_service")
    provider_npi = (inputs.get("rendering_provider") or {}).get("npi")
    if (not payload or not re.search(r"\bcigna\b", str(payer.get("displayName") or ""), re.I)
            or not network_participation.is_nmct_practice(practice_id)):
        return None
    if (not selected or not provider_npi or pos not in {"11", "10"}
            or inputs.get("service_date") != day or not source.get("location_id")
            or not (source.get("billing_provider") or {}).get("npi")):
        _deposit_rejected("visit_scope_unverified")
        return None
    if (benefits.get("active") is not True or benefits.get("service_date_matches") is False
            or not identity.patient_benefits_bound(comparison)
            or (result.get("coverage") or {}).get("status") != "active_today"
            or not result.get("patient_registration")):
        _deposit_rejected("active_patient_scope_unverified")
        return None
    if (any(result.get(key) for key in ("original_medicare", "deposit_protected", "qmb_protected", "cost_share_protected"))
            or (review.get("billing_protection") or {}).get("status") == "qmb"
            or prebooking_cash.public_program_reported(payload, benefits.get("plan_details") or {})
            or benefits.get("qmb_status") == "protected"
            or any(benefits.get(key) for key in ("has_secondary", "reported_secondary_payer", "resolved_secondary"))):
        _deposit_rejected("billing_protection_or_secondary")
        return None
    if (any(payload.get(key) for key in ("_prebooking_card_financial_conflict", "_prebooking_raw_conflicts",
                                         "_prebooking_additional_financial_conflict"))
            or any(benefits.get(key) for key in ("source_errors", "network_conflict", "coverage_status_conflict",
                                                "coverage_dates_invalid", "historical_only"))
            or result.get("network_status") == "out_of_network" or network_participation.participation_conflict(benefits)):
        _deposit_rejected("financial_or_coverage_conflict")
        return None
    if (result.get("collection_blocker") or result.get("planning_provisional") or result.get("recovery_pending")
            or recovery.get("uncertain_submission")
            or set(result.get("financial_gaps") or []) & {"billing_protection", "secondary_coverage", "service_coverage",
                 "payer_requirements", "payer_cost_estimator", "authorization", "referral", "diagnosis_applicability"}
            or any(row.get("conditions") or (row.get("benefits") or {}).get("source_errors") for row in rows)):
        _deposit_rejected("material_collection_blocker")
        return None
    if not _no_financial_receipts(payload, provider_npi):
        return None
    try:
        policy = prebooking_collection.configured_policy(practice_id, payer.get("stediId") or "")
    except (DatabaseError, RuntimeError, ValueError, KeyError, TypeError):
        return None
    if policy.get("mode") in {"defer_to_claim", "collect_verified_copay"}:
        _deposit_rejected("clinic_policy_disallows_deposit")
        return None
    data = {"codes": selected}
    _read_reference("cigna_no_value_reference", _attach_temporary_blue_cross_rates,
                    data, practice_id, inputs, source, "Cigna")
    reference = data.get("temporary_rate_reference") or {}
    reference_pos = reference.get("reference_place_of_service")
    home_office = (pos == "10" and inputs.get("telehealth_modality") == "audio_video" and len(selected) == 1
                   and selected[0].get("code") in {str(code) for code in (*range(99202, 99206), *range(99212, 99216))}
                   and selected[0].get("units") == 1 and not selected[0].get("modifiers"))
    if home_office and not reference.get("complete"):
        # A verified remote network record does not mean it has a remote fee.
        # The existing clinic policy also permits an exact office reference
        # when that one actual home video E/M has no remote reference.
        data = {"codes": selected}
        _read_reference("cigna_home_office_reference", _attach_temporary_blue_cross_rates,
                        data, practice_id, {**inputs, "place_of_service": "11"}, source, "Cigna")
        reference = data.get("temporary_rate_reference") or {}
        reference_pos = reference.get("reference_place_of_service")
    if reference_pos != pos and not (home_office and reference_pos == "11"):
        _deposit_rejected("reference_setting_unavailable")
        return None
    amount = eligible_amount({"nmct_bcbstx_refundable_advance_enabled": True, "payer": payer["displayName"],
        "checked_at": day, "payment_mode": "insurance", "billing_protection": review.get("billing_protection"),
        "temporary_rate_reference": reference, "codes": selected, "benefits": benefits,
        "price_range": {"mode": "services"}}, rows)
    if amount is None:
        _deposit_rejected("financial_terms_or_reference_unresolved")
        return None
    deposit_lines = [{"code": row["code"], "units": row["units"],
        "amount_cents": row["unit_reference_cents"] * row["units"], "basis": "bcbstx_rate_fallback",
        "source": str(row["source_reference"]) + (" (POS 11 office fee reference for POS 10 home video visit)"
                    if reference_pos != pos else "")} for row in reference["lines"]]
    paid = (review.get("payments") or {})
    payment = paid.get("amount_cents") if paid.get("reference") else 0
    if type(payment) is not int or payment < 0:
        return None
    collection_event("prebooking_evidence_received", stage="financial_evidence", source="cigna_no_value_policy",
                     outcome="approved_refundable_advance", amount_cents=max(0, amount - payment), count=len(deposit_lines))
    return {"amount_cents": max(0, amount - payment), "deposit_lines": deposit_lines,
            "payments_verified_cents": payment, "reference_place_of_service": reference_pos,
            "policy_reference": "Clinic-directed BCBS Texas fee-schedule deposit for missing payer financial terms"}



def append_estimation_references(selected: list[dict], rates: list[dict], practice_id: str,
                                 day: str, pos: str | None, *, source: dict | None = None, inputs: dict | None = None,
                                 product: dict | None = None, scoped_only: bool = False, payer_name: str = "") -> None:
    """Fill otherwise unpriced lines with approved, explicitly conditional references."""
    if not network_participation.is_nmct_practice(practice_id):
        return
    from app.insurance import prebooking_public_rates
    public = prebooking_public_rates.cached_rates(inputs["payer_id"], product or {}, source or {}, inputs) if inputs and source and inputs.get("payer_id") else {}
    from app.insurance import prebooking_uhc_rate_reference
    missing = [line for line in selected if not any(rate.get("code") == line["code"]
               and (rate.get("modifier") or "") == ",".join(line.get("modifiers") or [])
               and (not rate.get("line_id") or rate["line_id"] == line["id"]) for rate in rates)]
    appendix = (_read_reference("uhc_ma_appendix", prebooking_uhc_rate_reference.references, practice_id, payer_name,
        day, pos, source or {}, inputs or {}, product or {}, missing) or {}) if scoped_only and missing else {}
    for line in missing:
        published = public.get(line["code"]) if not line.get("modifiers") else None
        historical = historical_reference(line, source or {}, product or {})
        appendix_fee = appendix.get(line["code"]) if not line.get("modifiers") else None
        if scoped_only and not (published or historical or appendix_fee):
            continue
        fee = _read_reference("medicare_benchmark", medicare_fees.benchmark,
                              line["code"], line.get("modifiers") or [], day, pos) if not (published or historical or appendix_fee) else None
        if published:
            amount, basis = published["cents"], "tic_published_reference"
            evidence = published["sources"][0] if published["sources"] else {}
            reference_source = f"Public Transparency in Coverage file {evidence.get('url', '')} ({evidence.get('retrieved', '')})"
        elif historical:
            amount, basis, reference_source = historical["unit_allowed_cents"], "historical_adjudicated_reference", historical["source"]
        elif appendix_fee:
            amount, basis, reference_source = appendix_fee["allowed_cents"], "medicare_fee_benchmark", appendix_fee["source_reference"]
        elif fee:
            amount, basis, reference_source = fee["allowed_cents"], "medicare_fee_benchmark", fee["source_reference"]
        else:
            # A cash package or alternate code cannot establish a per-unit rate.
            unit = {**line, "units": 1}
            cash = _read_reference("word_cash_schedule", prebooking_cash.quote, practice_id,
                                   day, [unit], include_items=True, reference=True)
            items = (cash or {}).get("items") or []
            if len(items) != 1 or items[0].get("code") != line["code"] or items[0].get("units") != 1:
                continue
            amount, basis, reference_source = items[0]["amount_cents"], "clinic_cash_schedule_reference", cash["source"]
        if type(amount) is int and amount > 0:
            rates.append({"id": f"{basis}:{line['id']}", "line_id": line["id"], "code": line["code"],
                          "units": line["units"], "modifier": ",".join(line.get("modifiers") or []),
                          "allowed_cents": amount, "basis": basis, "source_reference": reference_source,
                          **({"source_sha256": appendix_fee["source_sha256"], "scope_issue": appendix_fee["scope_issue"]}
                             if appendix_fee and not (published or historical) else {})})


def historical_reference(line: dict, source: dict, product: dict) -> dict | None:
    from app.insurance import payer_allowance

    matches = [record for record in source.get("_prebooking_historical_rate_references") or []
               if record.get("id") == line["id"] and record.get("code") == line["code"]
               and record.get("modifiers") == (line.get("modifiers") or [])
               and record.get("units") == line["units"]
               and record.get("product_binding") == payer_allowance.product_binding(product)]
    return matches[0] if len(matches) == 1 else None
