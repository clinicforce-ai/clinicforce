"""Read only patient-bound planned procedure diagnoses from authorized eCW orders."""
from __future__ import annotations

import httpx

from app.insurance import ecw_backend, identity
from app.insurance.ecw.ecw_fields import _coding, _name, _reference
from app.insurance.stedi_benefits.diagnosis import code
from app.logs.collection_audit import collection_event


async def _visit_orders(policy, details, lines, day, *, referrals):
    """A matched referral order is a lead, not proof of payer approval."""
    chart_ids = details.get('_retained_chart_ids') or []
    patient_id = (policy.get('source') or {}).get('_patient_id') or (chart_ids[0] if len(chart_ids) == 1 else None)
    if not patient_id or not ecw_backend.configured():
        collection_event('prebooking_clinical_order_lookup', stage='financial_evidence',
            source='read_clinical_orders', outcome='unavailable', reason_code='chart_unbound' if not patient_id else 'ecw_not_configured')
        return {}
    if (patient_id not in chart_ids and identity.normalized(policy.get('member_id')) != identity.normalized(details.get('member_id'))):
        return {}
    client_id, issuer = ecw_backend.settings()
    reference = f'Patient/{patient_id}'
    async with httpx.AsyncClient(timeout=5, follow_redirects=False) as client:
        token = await ecw_backend._access_token(client, client_id, issuer, ecw_backend.SCOPES)
        patient = await ecw_backend._read(client, issuer, token, reference)
        first, last = _name(patient)
        if (patient.get('id') != patient_id or identity.birth_date(patient.get('birthDate')) != details['birth_date']
                or identity.normalized(first) != identity.normalized(details['given_name'])
                or identity.normalized(last) != identity.normalized(details['family_name'])):
            return {}
        orders, timed_out, failed = await ecw_backend._optional_search(client, issuer, token, 'ServiceRequest', {'patient': patient_id})
        if timed_out or failed:
            collection_event('prebooking_clinical_order_lookup', stage='financial_evidence', source='read_clinical_orders',
                outcome='unavailable', reason_code='ecw_deadline' if timed_out else 'ecw_source_unavailable')
            raise RuntimeError('Clinical order search was incomplete')
        selected = {line['code'] for line in lines}
        matches = {}
        for row in orders:
            if (row.get('status') not in {'active', 'completed'} or row.get('intent') != 'order'
                    or _reference(row.get('subject')) != reference
                    or str(row.get('occurrenceDateTime') or '')[:10] != day):
                continue
            services = selected & set(_coding(row.get('code'), 'procedure'))
            if referrals:
                if any("referral" in str(label).casefold() for label in row.get("category") or []):
                    for service in services:
                        matches[service] = True
                continue
            diagnoses = {value for item in _coding(row, 'diagnosis') if (value := code(item))}
            for condition in row.get('reasonReference') or []:
                ref = _reference(condition)
                if not ref or not ref.startswith('Condition/'):
                    continue
                resource = await ecw_backend._read(client, issuer, token, ref)
                if _reference(resource.get('subject')) == reference:
                    diagnoses.update(value for item in _coding(resource, 'diagnosis') if (value := code(item)))
            if diagnoses:
                for service in services:
                    matches.setdefault(service, set()).add(tuple(sorted(diagnoses)))
        if referrals:
            return matches
        # Competing order diagnoses require further clinical binding.
        verified = {service: list(next(iter(values))) for service, values in matches.items() if len(values) == 1}
        collection_event('prebooking_clinical_order_lookup', stage='financial_evidence', source='read_clinical_orders',
            outcome='matched' if verified else 'no_applicable_order_diagnosis', count=len(verified))
        return verified


async def order_diagnoses(policy, details, lines, day):
    return await _visit_orders(policy, details, lines, day, referrals=False)


async def visit_referrals(policy, details, lines, day):
    return await _visit_orders(policy, details, lines, day, referrals=True)
