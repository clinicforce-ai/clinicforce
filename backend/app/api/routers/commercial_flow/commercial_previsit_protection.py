"""Resolve booked Medicare Advantage billing protection from payer evidence."""
import asyncio
import logging

from app.api.routers import commercial_estimator as api
from .commercial_previsit_correction import corrected_coverage
from app.insurance import identity, insurance_product, payer_allowance, prebooking_secondary, stedi, stedi_financial
from app.insurance.stedi_benefits.qmb import current_ids, explicit_clearance_ids


def bound_protection(result, proof, plan, payer_id):
    comparison = result.get('identity') or result['benefits'].get('identity') or {}
    day = result.get('service_date')
    if (proof and comparison.get('binding') and proof.get('status') in {'qmb', 'not_qmb'}
            and proof.get('reference') and proof.get('verified_at') and payer_id
            and identity.patient_plan_applies(result['benefits'], comparison, day)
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
            or not identity.patient_plan_applies(benefits, comparison, day)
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
