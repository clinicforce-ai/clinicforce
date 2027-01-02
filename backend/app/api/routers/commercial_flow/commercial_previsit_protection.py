"""Resolve booked Medicare Advantage billing protection from payer evidence."""
import asyncio
import logging
import re

import httpx

from app.api.routers import commercial_estimator as api
from .commercial_previsit_correction import corrected_coverage
from app.insurance import identity, insurance_product, payer_allowance, prebooking_secondary, stedi, stedi_financial
from app.insurance.prebooking_transaction_lookup import ROOT
from app.insurance.stedi_benefits.qmb import current_ids, explicit_clearance_ids


async def retained_request(key, receipt):
    """Read the original 270 for a checksummed 271. Never submit a new inquiry."""
    if not re.fullmatch(r'ec_[a-zA-Z0-9-]{1,80}', receipt or ''):
        return {}
    try:
        async with httpx.AsyncClient(timeout=5, headers={'Authorization': key}) as client:
            response = await client.get(f'{ROOT}/{receipt}/v4/request')
            response.raise_for_status()
            document = response.json()['document']
            return document if isinstance(document, dict) else {}
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return {}


def dated_office_request(request, payload, source, payer_id, day):
    """A missing response date can be corroborated by the exact office request."""
    encounter = request.get('encounter') or {}
    service = (encounter.get('dates') or {}).get('service') or {}
    provider = (request.get('provider') or {}).get('npi')
    subscriber = request.get('subscriber') or {}
    person = api.commercial.payer_person(subscriber)
    returned = api.commercial.payer_person(payload.get('subscriber') or {})
    codes = encounter.get('services') or []
    return bool(day and identity.birth_date(service.get('start')) == day
                and (not service.get('end') or identity.birth_date(service['end']) == day)
                and request.get('payerId') == payer_id and not request.get('dependent')
                and provider and provider == (source.get('rendering_provider') or {}).get('npi')
                and provider == (payload.get('provider') or {}).get('npi')
                and (encounter.get('placeOfService') or {}).get('code') in (None, '11')
                and any(item.get('system') == 'STC' and item.get('value') == '98' for item in codes)
                and all(item.get('system') == 'STC' and item.get('value') in {'30', '98'} for item in codes)
                and identity.birth_date(person.get('dateOfBirth')) == identity.birth_date(returned.get('dateOfBirth'))
                and all(identity.normalized(person.get(key)) and
                        identity.normalized(person.get(key)) == identity.normalized(returned.get(key))
                        for key in ('memberId', 'firstName', 'lastName')))


def applies(benefits, comparison, day, request_date=None):
    if identity.patient_plan_applies(benefits, comparison, day):
        return True
    coverage = benefits.get('coverage_evidence') or {}
    return bool(day and request_date == day and benefits.get('service_date_matches') is None
                and identity.patient_benefits_bound(comparison) and benefits.get('active') is True
                and not benefits.get('coverage_dates_invalid') and not benefits.get('coverage_status_conflict')
                and coverage.get('status') == 'ACTIVE'
                and (not coverage.get('start') or coverage['start'] <= day)
                and (not coverage.get('end') or coverage['end'] >= day))


def bound_protection(result, proof, plan, payer_id):
    comparison = result.get('identity') or result['benefits'].get('identity') or {}
    day = result.get('service_date')
    if (proof and comparison.get('binding') and proof.get('status') in {'qmb', 'not_qmb'}
            and proof.get('reference') and proof.get('verified_at') and payer_id
            and applies(result['benefits'], comparison, day, proof.get('verified_office_request_date'))
            and comparison.get('binding') == proof.get('identity_binding')
            and proof.get('product_binding') == payer_allowance.product_binding(plan)
            and proof.get('payer_id') == payer_id and proof.get('service_date') == day):
        return proof
    return {}


async def resolve(result, inputs, source, payer_id, payload, practice_id, *, retained_only):
    """Use an exact office member's 271 or CMS HETS, never absence of QMB on a plan 271."""
    benefits = result.get('benefits') or {}
    comparison = benefits.get('identity') or {}
    day = inputs.get('service_date')
    if (not isinstance(payload, dict) or payload.get('_ecw_response') or not result.get('appointment_id')
            or result.get('service_date') != day or result.get('eligibility_request_state') != 'complete'
            or not comparison.get('binding') or benefits.get('has_secondary') or benefits.get('source_errors')
            or benefits.get('qmb_status') == 'protected' or not payer_id
            or result.get('payment_mode') != 'insurance' or benefits.get('historical_only')
            or not api.network_participation.is_nmct_practice(practice_id)):
        return
    plan = api.commercial.plan_details(payload)
    if len(plan.get('names') or []) != 1 or not insurance_product.is_medicare_advantage(plan['names']):
        return
    prior = bound_protection(result, result.get('billing_protection'), plan, payer_id)
    if prior:
        return
    coverage = corrected_coverage(api._coverage_snapshot(inputs, source), result, payload)
    fresh = identity.stedi_response_identity(payload, coverage)
    if (not coverage.get('coverage_id') or not coverage.get('patient_id')
            or not fresh.get('payer_self_subscriber') or fresh.get('binding') != comparison['binding']
            or coverage.get('active_coverages') != 1 or coverage.get('other_active_coverage')
            or coverage.get('appointment_id') != result['appointment_id']
            or api.commercial.eligibility_errors(payload)):
        return
    person = api.commercial.payer_person(payload.get('subscriber') or {})
    details = dict(given_name=person.get('firstName'), family_name=person.get('lastName'),
                   birth_date=identity.birth_date(person.get('dateOfBirth')),
                   member_id=person.get('memberId'), relationship='self')
    if (not details['birth_date'] or details['birth_date'] != identity.birth_date(coverage.get('patient_birth_date'))
            or not all(identity.normalized(details[name]) == identity.normalized(coverage.get(key))
                       for name, key in [('given_name', 'patient_first'), ('family_name', 'patient_last')])):
        return
    verified_date = None
    if not applies(benefits, comparison, day):
        if not retained_only or not applies(benefits, comparison, day, day):
            return
        key = stedi_financial.credentials(practice_id)
        if not key:
            return
        request = await retained_request(key, payload.get('id'))
        try:
            if not dated_office_request(request, payload, source, payer_id, day):
                return
        except (AttributeError, KeyError, TypeError, ValueError):
            return
        verified_date = day
    ids = current_ids(payload, day)
    clearance = explicit_clearance_ids(payload, day)
    if ids or clearance:
        proof = {'status': 'qmb' if ids else 'not_qmb', 'reference': (ids or clearance)[0],
                 'verified_at': api._now(), 'source': 'Stedi'}
    else:
        key = stedi_financial.credentials(practice_id)
        npi = (source.get('billing_provider') or {}).get('npi')
        if not key or not npi:
            return
        client = stedi.Client(stedi.Settings('production', key))
        try:
            proof = await asyncio.wait_for(prebooking_secondary.verify_medicare_protection(
                client, payload, details, {'billing_npi': npi}, day, day, [], retained_only=retained_only), 20)
        except Exception as exc:
            logging.getLogger(__name__).warning('Booked HETS protection unavailable (%s)', type(exc).__name__)
            return
        if not proof or proof.get('status') not in {'qmb', 'not_qmb'}:
            return
        proof = {**proof, 'source': 'CMS HETS', 'verified_at': proof.get('verified_at') or api._now()}
    if verified_date:
        proof['verified_office_request_date'] = verified_date
    result['billing_protection'] = {**proof, 'identity_binding': comparison['binding'],
        'product_binding': payer_allowance.product_binding(plan), 'payer_id': payer_id, 'service_date': day}


def validate_saved(result, context):
    proof = result.get('billing_protection') or {}
    if proof.get('source') in {'CMS HETS', 'Stedi'}:
        plan = (result.get('plan_details') or {}).get('stedi') or {}
        result['billing_protection'] = bound_protection(result, proof, plan, context.get('payer_id'))


async def saved_projection(case, practice_id):
    await restore(case, practice_id)
    return api._previsit_result(case, practice_id)


async def restore(case, practice_id):
    """Read a retained receipt on a saved visit without submitting an eligibility request."""
    context = case['previsit_context']
    result = context['result']
    if ((case.get('previsit') or {}).get('request_state') != 'complete'
            or not case.get('previsit_raw_object_key') or not case.get('previsit_raw_sha256')
            or result.get('billing_protection') or not result.get('appointment_id')
            or not insurance_product.is_medicare_advantage(
                ((result.get('plan_details') or {}).get('stedi') or {}).get('names'))):
        return
    try:
        payload = await api.run_in_threadpool(api.object_store.verified_json,
            case['previsit_raw_object_key'], case['previsit_raw_sha256'])
    except Exception:
        return
    result['eligibility_request_state'] = 'complete'
    await resolve(result, context['inputs'], context['source'], context.get('payer_id'), payload,
                  practice_id, retained_only=True)
