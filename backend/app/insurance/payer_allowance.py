"""Visit-bound payer out-of-network allowances documented by clinic administrators."""
from __future__ import annotations

import hashlib
import json
import re


def product_binding(plan: dict | None) -> str:
    """Bind a manual payer quote to the product identifiers returned with benefits."""
    if not isinstance(plan, dict):
        return ''
    scope = {key: sorted(str(value).strip().casefold() for value in plan.get(key) or [] if value)
             for key in ('names', 'network_names')}
    scope.update({key: str(plan.get(key) or '').strip().casefold()
                  for key in ('plan_number', 'group_number')})
    if not any(scope.values()):
        return ''
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def quoted_rates(review: dict, selected: list[dict], *, payer_id: str, service_date: str,
                 provider_npi: str, place_of_service: str, patient_binding: str,
                 product_binding: str) -> list[dict]:
    """Return only quotes that still match the exact selected visit context."""
    quotes = review.get('payer_allowances') or {}
    if not isinstance(quotes, dict) or not all((payer_id, service_date, provider_npi,
                                               place_of_service, patient_binding, product_binding)):
        return []
    rates = []
    for line in selected:
        quote = quotes.get(line.get('id'))
        if not isinstance(quote, dict):
            continue
        modifiers = ','.join(line.get('modifiers') or [])
        units = line.get('units')
        amount = quote.get('unit_allowed_cents')
        if (not quote.get('id') or not quote.get('reference') or not quote.get('verified_at')
                or quote.get('channel') not in {'payer_portal', 'payer_phone', 'payer_document'}
                or type(amount) is not int or not 0 < amount <= 100_000_000
                or quote.get('payer_id') != payer_id or quote.get('code') != line.get('code')
                or quote.get('modifiers') != modifiers or quote.get('units') != units
                or quote.get('service_date') != service_date
                or str(quote.get('valid_through') or '') < service_date
                or quote.get('provider_npi') != provider_npi
                or quote.get('place_of_service') != place_of_service
                or quote.get('patient_binding') != patient_binding
                or quote.get('product_binding') != product_binding):
            continue
        rates.append({'id': quote['id'], 'line_id': line['id'], 'code': line['code'], 'modifier': modifiers,
                      'units': units, 'product_binding': product_binding,
                      'allowed_cents': amount, 'basis': 'payer_out_of_network',
                      'source_reference': 'Payer quote ' + quote['reference'],
                      'verified_at': quote['verified_at'], 'service_date': service_date,
                      'provider_npi': provider_npi, 'place_of_service': place_of_service,
                      'patient_binding': patient_binding})
    return rates


def electronic_rates(primary: dict, selected: list[dict], *, service_date: str, provider_npi: str,
                     place_of_service: str, patient_binding: str, product_binding: str) -> list[dict]:
    """Recognize a payer's explicit per-unit allowance, not an EB copay or limit."""
    from app.insurance.stedi_benefits.fields import (
        _benefit_notes, _dates_apply, _network_indicator, _procedure, _stedi_cents, _stedi_entries, coverage_kind,
    )

    if not all((service_date, provider_npi, place_of_service, patient_binding, product_binding)):
        return []
    rates = []
    for line in selected:
        payload = (primary.get("_procedure_payloads") or {}).get(line["id"], {})
        if ((payload.get("provider") or {}).get("npi") != provider_npi
                or not re.fullmatch(r"ec_[A-Za-z0-9-]{1,80}", str(payload.get("id") or ""))
                or line.get("modifiers")):
            continue
        for row in _stedi_entries(payload):
            if (row.get("code") != "D" or _network_indicator(row) not in {"N", "OUT_OF_NETWORK"}
                    or _procedure(row) != line["code"] or coverage_kind(row, payload) == "supplementary"
                    or place_of_service not in {place.get("code") for place in row.get("placesOfService") or []
                                                if isinstance(place, dict)}
                    or not _dates_apply(row.get("dates") or {}, service_date)):
                continue
            notes = [str(value).strip().rstrip(".").casefold() for value in (
                *(_benefit_notes([row.get("messages"), row.get("additionalInformation")])),
                row.get("benefitDescription") or row.get("name") or "") if value]
            if set(notes) != {"out-of-network allowed amount per unit"}:
                continue
            amount = _stedi_cents(row.get("benefitAmount"))
            if not amount:
                continue
            ref = payload["id"] + ":" + row["evidence_path"]
            rates.append({"id": ref, "line_id": line["id"], "code": line["code"], "modifier": "",
                          "units": line["units"], "product_binding": product_binding, "allowed_cents": amount,
                          "basis": "payer_out_of_network", "source_reference": "Stedi 271 " + ref,
                          "verified_at": service_date, "service_date": service_date, "provider_npi": provider_npi,
                          "place_of_service": place_of_service, "patient_binding": patient_binding})
    return rates


def reconcile_quotes(saved: list[dict], electronic: list[dict]) -> list[dict]:
    """Keep differing evidence so the shared pricing engine flags a rate conflict."""
    results = list(saved)
    for row in electronic:
        if not any(existing["line_id"] == row["line_id"] and existing["allowed_cents"] == row["allowed_cents"]
                   for existing in results):
            results.append(row)
    return results



def verified_balance_billing(review: dict, quoted: list[dict], selected: list[dict]) -> int | None:
    """A signed-off visit charge cap is separate from the payer's allowed amount."""
    entries = review.get("payer_allowances") or {}
    if len(quoted) != len(selected) or len({row["line_id"] for row in quoted}) != len(selected):
        return None
    total = 0
    for rate in quoted:
        entry = entries.get(rate["line_id"]) or {}
        rule = entry.get("balance_billing") or {}
        amount = rule.get("max_additional_cents")
        if (not entry.get("actor_id") or not rule.get("compliance_reference") or not rule.get("charge_reference")
                or type(amount) is not int or not 0 <= amount <= 100_000_000
                or rule.get("permission") != ("permitted" if amount else "prohibited")):
            return None
        total += amount
    return total if total <= 100_000_000 else None
