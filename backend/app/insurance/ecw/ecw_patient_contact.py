"""Read one confirmed eCW Patient contact for a card email request."""
from __future__ import annotations

import re
from datetime import date
from types import ModuleType

import httpx

from app.core.clinic_email import _address
from app.insurance.ecw.ecw_identity_fields import _patient_matches
from app.insurance.ecw.ecw_patients import patient_account_number


async def patient_email_for_card_request(backend: ModuleType, clinic_patient: dict, *,
                                         transport: httpx.AsyncBaseTransport | None = None) -> str:
    """Require one current Patient.telecom email on the exact linked patient."""
    patient_id = str(clinic_patient.get('ecw_patient_id') or '')
    if clinic_patient.get('identity_status') != 'confirmed' or not re.fullmatch(r'[A-Za-z0-9.\-]{1,200}', patient_id):
        raise backend.EcwBackendError('Confirm this patient in eCW before emailing a card request.')
    client_id, issuer = backend.settings()
    try:
        async with httpx.AsyncClient(timeout=18, follow_redirects=False, transport=transport) as client:
            token = await backend._access_token(client, client_id, issuer, scopes=('system/Patient.read',))
            patient, timed_out = await backend._bounded_read(client, issuer, token, f'Patient/{patient_id}')
    except httpx.HTTPError:
        raise backend.EcwBackendError('The eCW patient email could not be checked. Try again later.') from None
    if timed_out:
        raise backend.EcwBackendError('The eCW patient email check timed out. Try again later.')
    profile = {'patient_first_name': clinic_patient.get('given_name'),
               'patient_last_name': clinic_patient.get('family_name'),
               'patient_birth_date': clinic_patient.get('birth_date')}
    if (patient.get('resourceType') != 'Patient' or patient.get('id') != patient_id
            or not _patient_matches(patient, profile, family_suffix=True)
            or (clinic_patient.get('ecw_account_number') and
                patient_account_number(patient) != clinic_patient['ecw_account_number'])):
        raise backend.EcwBackendError('The eCW patient record no longer matches this clinic patient. Reconfirm the patient before sending.')
    today = date.today().isoformat()
    addresses = {}
    for row in patient.get('telecom', []):
        if not isinstance(row, dict) or row.get('system') != 'email' or row.get('use') == 'old':
            continue
        period = row.get('period') or {}
        if not isinstance(period, dict) or (period.get('start') and str(period['start'])[:10] > today) or (period.get('end') and str(period['end'])[:10] < today):
            continue
        try:
            value = _address(str(row.get('value') or '').strip())
            addresses[value.casefold()] = value
        except ValueError:
            continue
    if not addresses:
        raise backend.EcwBackendError('No current patient email is available in eCW. Add or correct it in eCW, then try again.')
    if len(addresses) != 1:
        raise backend.EcwBackendError('eCW lists multiple patient emails. Resolve the preferred address in eCW before sending.')
    return next(iter(addresses.values()))
