"""Approved planning prices and refundable deposit references for pre-booking."""

from __future__ import annotations

from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError

from app.insurance import commercial, medicare_fees, network_participation, prebooking_cash
from app.logs.collection_audit import collection_event

_APPROVED_LINE_BASES = {
    "clinic_contract", "payer_fee_schedule", "aetna_fee_schedule", "prior_contract_reference",
    "bcbstx_rate_fallback", "medicare_fee_schedule", "payer_out_of_network",
    "medicare_fee_benchmark", "clinic_cash_schedule_reference", "tic_published_reference",
}


def _read_reference(source, lookup, *args, **kwargs):
    try:
        return lookup(*args, **kwargs)
    except (DatabaseError, BotoCoreError, ClientError, commercial.CommercialError,
            RuntimeError, ValueError, KeyError, TypeError, OSError):
        collection_event("prebooking_recovery_attempt", stage="prebooking", source=source, outcome="source_unavailable")
        return None


def references(result: dict, practice_id: str, day: str, selected: list[dict]) -> tuple[list[dict], bool]:
    """Resolve comparable fees without repurposing them as a payer allowance."""
    scoped = result.get("_pricing_scope") or {}
    matches = {}
    for line_id, price in (scoped.get("priced_rows") or {}).items():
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
                if str(fee.get("source_reference") or "").startswith("library:"):
                    matches[fee["id"]] = (fee["unit_reference_cents"] * fee["units"],
                                          "bcbstx_rate_fallback", fee["source_reference"])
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



def append_estimation_references(selected: list[dict], rates: list[dict], practice_id: str,
                                 day: str, pos: str | None, *, source: dict | None = None, inputs: dict | None = None,
                                 product: dict | None = None) -> None:
    """Fill otherwise unpriced lines with approved, explicitly conditional references."""
    if not network_participation.is_nmct_practice(practice_id):
        return
    from app.insurance import prebooking_public_rates
    public = prebooking_public_rates.cached_rates(inputs["payer_id"], product or {}, source or {}, inputs) if inputs and source and inputs.get("payer_id") else {}
    for line in selected:
        if any(rate.get("code") == line["code"]
               and (rate.get("modifier") or "") == ",".join(line.get("modifiers") or [])
               and (not rate.get("line_id") or rate["line_id"] == line["id"]) for rate in rates):
            continue
        published = public.get(line["code"]) if not line.get("modifiers") else None
        fee = _read_reference("medicare_benchmark", medicare_fees.benchmark,
                              line["code"], line.get("modifiers") or [], day, pos) if not published else None
        if published:
            amount, basis = published["cents"], "tic_published_reference"
            evidence = published["sources"][0] if published["sources"] else {}
            source = f"Public Transparency in Coverage file {evidence.get('url', '')} ({evidence.get('retrieved', '')})"
        elif fee:
            amount, basis, source = fee["allowed_cents"], "medicare_fee_benchmark", fee["source_reference"]
        else:
            # A cash package or alternate code cannot establish a per-unit rate.
            unit = {**line, "units": 1}
            cash = _read_reference("word_cash_schedule", prebooking_cash.quote, practice_id,
                                   day, [unit], include_items=True, reference=True)
            items = (cash or {}).get("items") or []
            if len(items) != 1 or items[0].get("code") != line["code"] or items[0].get("units") != 1:
                continue
            amount, basis, source = items[0]["amount_cents"], "clinic_cash_schedule_reference", cash["source"]
        if type(amount) is int and amount > 0:
            rates.append({"id": f"{basis}:{line['id']}", "line_id": line["id"], "code": line["code"],
                          "units": line["units"], "modifier": ",".join(line.get("modifiers") or []),
                          "allowed_cents": amount, "basis": basis, "source_reference": source})
