"""Resolve an eCW payer against Stedi's live Payer Network before sending PHI."""
from __future__ import annotations

import re
from typing import Any

import httpx


SEARCH_URL = "https://payers.us.stedi.com/2024-04-01/payers/search"
ORIGINAL_MEDICARE_STEDI_IDS = frozenset({'CMS', 'CMSMED', 'JDNSN', 'TPTWE'})
_FILLER = {"and", "of", "the", "inc", "company", "insurance"}
_STATE_ABBREVIATIONS = dict(zip(
    "alabama alaska arizona arkansas california colorado connecticut delaware florida georgia hawaii idaho illinois indiana iowa kansas kentucky louisiana maine maryland massachusetts michigan minnesota mississippi missouri montana nebraska nevada newhampshire newjersey newmexico newyork northcarolina northdakota ohio oklahoma oregon pennsylvania rhodeisland southcarolina southdakota tennessee texas utah vermont virginia washington westvirginia wisconsin wyoming districtofcolumbia".split(),
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split(),
))


def original_medicare_route(payer: dict | None) -> bool:
    """HETS attestation follows the actual CMS eligibility route, not a plan label."""
    return (str((payer or {}).get('primaryPayerId') or '').upper() == 'CMS'
            or str((payer or {}).get('stediId') or '').upper() in ORIGINAL_MEDICARE_STEDI_IDS)


def original_medicare_271(payload: dict | None) -> bool:
    """Recognize CMS Part B evidence when a Texas MAC ID is echoed as payerId."""
    payload = payload or {}
    payer_id = str(payload.get('payerId') or '').upper()
    if payer_id in ORIGINAL_MEDICARE_STEDI_IDS:
        return True
    if payer_id != '04412':
        return False
    payer = payload.get('payer') or {}
    if not isinstance(payer, dict):
        return False
    name = payer.get('name') or payer.get('lastName')
    if isinstance(name, dict):
        name = name.get('organization')
    if str(name or '').strip().upper() != 'CMS':
        return False
    from app.insurance.stedi_benefits.fields import _stedi_entries
    # The CMS Texas MAC response can carry the legacy or current Stedi
    # projection. Inactive Part B identifies the route, not active coverage.
    if any(str(row.get('insuranceTypeCode') or row.get('insuranceType') or '').upper() in {'MB', 'MEDICARE_PART_B', 'MEDICARE PART B'}
           and str(row.get('status') or row.get('code') or '').upper() in {'1', '6', 'ACTIVE', 'ACTIVE_COVERAGE', 'INACTIVE', 'INACTIVE_COVERAGE'}
           and '30' in (row.get('serviceTypeCodes') or []) for row in _stedi_entries(payload)):
        return True
    from app.insurance.prebooking_271 import _segments
    segments, _, repeat = _segments(payload.get('x12'))
    if [segment[:2] for segment in segments if segment[0] == 'ST'] != [['ST', '271']]:
        return False
    loop = ''
    for row in segments:
        if row[0] == 'HL' and len(row) > 3:
            loop = row[3]
        elif (loop == '22' and row[0] == 'EB' and len(row) > 4 and row[1] in {'1', '6'}
              and row[4] == 'MB' and '30' in row[3].split(repeat)):
            return True
    return False


def active_part_b_271(payload: dict | None, service_date: str, service_category: str = "30") -> bool:
    """Require an explicit current Part B medical status before pricing an office visit."""
    from app.insurance.stedi_benefits.fields import _dates_apply, _stedi_entries

    def current(row: dict) -> bool:
        index = row.get('plan_index')
        plans = (payload or {}).get('plans') or []
        plan = plans[index] if type(index) is int and 0 <= index < len(plans) else {}
        person = (payload or {}).get('dependent') or (payload or {}).get('subscriber') or {}
        bounds = (person.get('dates') or {}, (payload or {}).get('planDateInformation') or {},
                  plan.get('planDateInformation') or {}, plan.get('dates') or {},
                  row.get('benefitsDateInformation') or {}, row.get('dates') or {})
        try:
            return all(_dates_apply(bound, service_date) for bound in bounds)
        except (TypeError, ValueError):
            return False

    statuses = [row for row in _stedi_entries(payload or {})
                if row.get('code') in {'status', '1', '6'}]
    part_b = [row for row in statuses
              if str(row.get('insuranceType') or row.get('insuranceTypeCode') or '').upper()
                  in {'MEDICARE_PART_B', 'MB'}
              and service_category in [str(code) for code in row.get('serviceTypeCodes') or []]
              and current(row)]
    return bool(part_b) and all(
        row.get('status') in {None, 'ACTIVE', 'ACTIVE_COVERAGE'} and row.get('code') != '6'
        for row in part_b)


def original_medicare_record(name: str, plan: str) -> bool:
    """Recognize the explicit eCW Part B record without using patient age."""
    return plan == 'MB' and bool(re.fullmatch(r'Medicare(?: of)? (?:Texas|TX)(?: Part B)?', name, re.I))


def original_medicare_result(result: dict, source: dict) -> bool:
    """Keep a recorded or response-proven Part B visit on the insurance path."""
    return ((result.get('benefits') or {}).get('original_medicare') is True
            or original_medicare_route({'stediId': (result.get('stedi_payer') or {}).get('id')})
            or original_medicare_record(str(result.get('payer') or ''), str(source.get('plan') or '')))


def enrollment_required(payer: dict | None) -> bool:
    return original_medicare_route(payer) or (
        ((payer or {}).get('transactionSupport') or {}).get('eligibilityCheck') == 'ENROLLMENT_REQUIRED')


def enrollment_error(payer: dict | None) -> str:
    if original_medicare_route(payer):
        return 'Original Medicare Part A/B eligibility requires CMS HETS enrollment for the clinic billing NPI through Stedi. The clinic administrator must complete the provider attestation before checking coverage.'
    return 'This insurer requires a live clinic enrollment before coverage can be checked.'


def original_medicare_routing_conflict(payer: dict | None, *, product: str = '', issuer: str = '') -> bool:
    """Do not submit a known issuer or MA product to HETS because of a stale Part B code."""
    if not original_medicare_route(payer):
        return False
    from app.insurance.insurance_product import is_medicare_advantage
    return (is_medicare_advantage([product]) or bool(re.search(
        r'\b(?:united\s*healthcare|uhc|bcbs|blue\s*cross|aetna|humana|cigna)\b', issuer, re.I)))


def _words(value: str) -> list[str]:
    return [word for word in re.findall(r"[a-z0-9]+", value.casefold()) if word not in _FILLER]


def _same_name(observed: str, candidate: str, operating_states: list[str]) -> bool:
    left, right = _words(observed), _words(candidate)
    if left == right and left:
        return True
    # A payer that operates in Texas may still be named for another state.
    # Match the state in the payer's actual name, then check its listed scope.
    two_word_state = _STATE_ABBREVIATIONS.get("".join(right[-2:]))
    state = two_word_state or _STATE_ABBREVIATIONS.get(right[-1] if right else "")
    return (len(left) >= 3 and len(right) >= 3 and left[:-1] == right[:-(2 if two_word_state else 1)]
            and left[-1].upper() == state and state in operating_states)


def generic_ecw_name_matches(name: str, payer: dict) -> bool:
    """Apply the same verified generic chart alias during route and policy matching."""
    return (_words(name) == ['humana', 'health', 'plan']
            and _words(payer.get('displayName') or '') == ['humana']
            and str(payer.get('primaryPayerId') or '') == '61101'
            and (not payer.get('coverageTypes') or 'medical' in payer['coverageTypes'])
            and (payer.get('transactionSupport') or {}).get('eligibilityCheck') in {'SUPPORTED', 'ENROLLMENT_REQUIRED'})


def matching_payers(items: list[dict[str, Any]], name: str, identifiers: list[str]) -> list[dict]:
    """Retain exact supported matches, including genuine routing ambiguity."""
    eligible = [row.get("payer", {}) for row in items if isinstance(row, dict)]
    eligible = [payer for payer in eligible if payer.get("transactionSupport", {}).get("eligibilityCheck") in {"SUPPORTED", "ENROLLMENT_REQUIRED"}
                and (not payer.get("coverageTypes") or "medical" in payer["coverageTypes"])]
    observed_ids = {value.casefold().strip() for value in identifiers if isinstance(value, str) and value.strip()}
    by_id = [payer for payer in eligible if observed_ids.intersection(
        str(value).casefold() for value in [payer.get("primaryPayerId"), payer.get("stediId"), *payer.get("aliases", [])] if value)]
    by_name = [payer for payer in eligible if _same_name(name, payer.get("displayName", ""), payer.get("operatingStates") or [])]
    # eCW uses this generic Humana label without a payer ID. The directory's
    # primary medical Humana route is unambiguous even when its search also
    # suggests state Medicaid and other Humana subsidiaries.
    if not by_id and not by_name:
        by_name = [payer for payer in eligible if generic_ecw_name_matches(name, payer)]
    matches = by_id or by_name or [payer for payer in eligible if any(_same_name(name, candidate, payer.get("operatingStates") or [])
        for candidate in [payer.get("displayName", ""), *payer.get("names", [])] if isinstance(candidate, str))]
    unique = {payer.get("stediId"): payer for payer in matches if isinstance(payer.get("stediId"), str)}
    return list(unique.values())


def select_payer(items: list[dict[str, Any]], name: str, identifiers: list[str]) -> dict | None:
    matches = matching_payers(items, name, identifiers)
    return matches[0] if len(matches) == 1 else None


async def payer_suggestions(query: str, api_key: str, *, transport: httpx.AsyncBaseTransport | None = None) -> list[dict]:
    """Return medical payers, marking any without a Stedi eligibility route."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), transport=transport) as client:
        response = await client.get(SEARCH_URL, params={"query": query[:200], "pageSize": 100},
                                    headers={"Authorization": api_key})
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("Invalid payer search response")
    suggestions = {}
    for row in payload["items"]:
        payer = row.get("payer") if isinstance(row, dict) else None
        if not isinstance(payer, dict):
            continue
        support = payer.get("transactionSupport")
        types = payer.get("coverageTypes")
        payer_id, name = payer.get("stediId"), payer.get("displayName")
        if (not isinstance(support, dict) or support.get("eligibilityCheck") not in {"SUPPORTED", "ENROLLMENT_REQUIRED", "NOT_SUPPORTED"}
                or types and (not isinstance(types, list) or "medical" not in types)
                or not isinstance(payer_id, str) or not payer_id
                or not isinstance(name, str) or not name):
            continue
        option = {"id": payer_id, "name": name}
        if support["eligibilityCheck"] == "NOT_SUPPORTED":
            option["eligibility_support"] = "NOT_SUPPORTED"
        suggestions.setdefault(payer_id, option)
    return sorted(suggestions.values(), key=lambda row: row.get("eligibility_support") == "NOT_SUPPORTED")[:10]


async def unsupported_payer(payer_id: str, api_key: str,
                            *, transport: httpx.AsyncBaseTransport | None = None) -> dict | None:
    """Verify one exact unsupported medical payer without sending a patient inquiry."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), transport=transport) as client:
        response = await client.get(SEARCH_URL, params={"query": payer_id[:200], "pageSize": 100},
                                    headers={"Authorization": api_key})
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        raise ValueError("Invalid payer search response")
    matches = [row["payer"] for row in payload.get("items", []) if isinstance(row, dict)
               and isinstance(row.get("payer"), dict)
               and row["payer"].get("stediId") == payer_id
               and (row["payer"].get("transactionSupport") or {}).get("eligibilityCheck") == "NOT_SUPPORTED"
               and (not row["payer"].get("coverageTypes") or "medical" in row["payer"]["coverageTypes"])]
    return matches[0] if matches and all(row == matches[0] for row in matches) else None


async def search_payer(name: str, identifiers: list[str], api_key: str,
                       *, transport: httpx.AsyncBaseTransport | None = None, plan: str | None = None,
                       candidates: list[dict] | None = None) -> dict | None:
    if not api_key or not (name or identifiers):
        return None
    # Original Medicare Part B uses CMS/HETS for eligibility, including state
    # MAC labels. Never route Medicare Advantage or a supplement to CMS.
    identifiers = [value for value in identifiers if isinstance(value, str)]
    if (original_medicare_record(name, plan or '')
            and not any(value.strip().upper() not in {'CMS', 'CMSMED', 'MB', '04412', 'TPTWE'} for value in identifiers)):
        name, identifiers = 'CMS', ['CMS']
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), transport=transport) as client:
        # Search exact eCW payer IDs first; a name search may omit their record.
        by_id = []
        for identifier in dict.fromkeys(value.strip() for value in identifiers if isinstance(value, str) and value.strip()):
            response = await client.get(SEARCH_URL, params={"query": identifier[:200], "pageSize": 100},
                                        headers={"Authorization": api_key})
            response.raise_for_status()
            payload = response.json()
            if isinstance(payload, dict) and isinstance(payload.get("items"), list):
                by_id.extend(match for row in payload['items']
                             if (match := select_payer([row], '', [identifier])))
        by_id = list({row['stediId']: row for row in by_id}.values())
        if len(by_id) != 0:
            if candidates is not None:
                candidates.extend({**row, 'match_basis': 'identifier'} for row in by_id)
            if len(by_id) == 1:
                return by_id[0]
            exact_name = [row for row in by_id if _words(name) and _words(name) == _words(row.get('displayName', ''))]
            return exact_name[0] if len(exact_name) == 1 else None
        if not name:
            return None
        response = await client.get(SEARCH_URL, params={"query": name[:200], "pageSize": 100},
                                    headers={"Authorization": api_key})
        response.raise_for_status()
        payload = response.json()
        matches = matching_payers(payload['items'], name, []) if isinstance(payload, dict) and isinstance(payload.get('items'), list) else []
        if candidates is not None:
            if matches:
                candidates.extend({**row, 'match_basis': 'name_or_alias'} for row in matches)
            elif isinstance(payload, dict):
                # Directory suggestions are explicitly unverified and can only
                # be used after clinician selection; never auto-select one.
                suggestions = [row.get('payer') or {} for row in payload.get('items') or [] if isinstance(row, dict)]
                suggestions = {row['stediId']: row for row in suggestions if row.get('stediId')
                    and row.get('transactionSupport', {}).get('eligibilityCheck') in {'SUPPORTED', 'ENROLLMENT_REQUIRED'}
                    and (not row.get('coverageTypes') or 'medical' in row['coverageTypes'])}
                candidates.extend({**row, 'match_basis': 'directory_suggestion'} for row in list(suggestions.values())[:5])
        return matches[0] if len(matches) == 1 else None


async def eligibility_enrolled(payer_id: str, npi: str, api_key: str, *, transport=None) -> bool:
    """Read enrollment before a paid request; never create an enrollment."""
    return (await eligibility_enrollment(payer_id, npi, api_key, transport=transport))['status'] == 'LIVE'


async def eligibility_enrollment(payer_id: str, npi: str, api_key: str, *, transport=None) -> dict:
    """Report exact provider/payer eligibility state, including read failures.

    No status filter: non-live enrollment must not look like an absent record.
    Pagination uses only the documented token on the fixed Stedi endpoint.
    """
    statuses = set()
    # Stedi's LIVE Texas Part B HETS enrollment covers CMS eligibility for the
    # same billing NPI; the directory exposes CMS and the state MAC separately.
    payer_ids = {payer_id, 'TPTWE'} if original_medicare_route({'stediId': payer_id}) else {payer_id}
    params = {'payerIds': sorted(payer_ids), 'providerNpis': npi,
              'transactions': 'eligibilityCheck', 'pageSize': 100}
    async with httpx.AsyncClient(timeout=httpx.Timeout(10, connect=5), transport=transport) as client:
        try:
            seen = set()
            for _ in range(10):
                response = await client.get('https://enrollments.us.stedi.com/2024-09-01/enrollments',
                    params=params, headers={'Authorization': api_key})
                response.raise_for_status()
                payload = response.json()
                if not isinstance(payload, dict) or not isinstance(payload.get('items'), list):
                    raise ValueError('Invalid enrollment response')
                for row in payload['items']:
                    if (row.get('payer', {}).get('stediPayerId') in payer_ids
                            and row.get('provider', {}).get('npi') == npi
                            and row.get('transactions', {}).get('eligibilityCheck', {}).get('enroll') is True):
                        statuses.add(row.get('status'))
                if 'LIVE' in statuses:
                    return {'status': 'LIVE', 'reason_code': 'enrollment_live'}
                token = payload.get('nextPageToken')
                if not token:
                    break
                if not isinstance(token, str) or token in seen:
                    raise ValueError('Invalid enrollment pagination')
                seen.add(token)
                params['pageToken'] = token
            else:
                raise ValueError('Incomplete enrollment search')
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            return {'status': 'LOOKUP_FAILED', 'reason_code': 'enrollment_lookup_failed'}
    status = next((value for value in ('PROVIDER_ACTION_REQUIRED', 'STEDI_ACTION_REQUIRED', 'PROVISIONING',
                                      'SUBMITTED', 'DRAFT', 'REJECTED', 'CANCELED') if value in statuses),
                  'UNKNOWN' if statuses else 'MISSING')
    reason = ('enrollment_pending' if status in {'STEDI_ACTION_REQUIRED', 'PROVISIONING', 'SUBMITTED'}
              else 'enrollment_' + status.lower())
    return {'status': status, 'reason_code': reason}
