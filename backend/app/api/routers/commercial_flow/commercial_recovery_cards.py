"""Commercial recovery cards workflow."""
from __future__ import annotations

from app.api.routers import commercial_estimator as _api
from app.insurance import published_plan_benefits


def _unique_ecw_member_conflict(card_check: dict, coverage: dict) -> bool:
    return (card_check['status'] == 'conflict' and card_check['conflicts'] == ['member_id']
            and not card_check['differences'] and coverage['active_coverages'] == 1
            and not coverage.get('other_active_coverage') and coverage['patient_id']
            and coverage['coverage_id'] and coverage['member_id'])


def _independent_ecw_policy_check(card_check: dict, coverage: dict, source: dict, day: str) -> bool:
    """Check the selected first eCW policy without borrowing a conflicting card ID."""
    if (card_check.get('status') != 'conflict' or card_check.get('alternative_supported')
            or coverage.get('active_coverages') != 2 or not day
            or not all(coverage.get(key) for key in ('patient_id', 'coverage_id', 'member_id',
                                                     'relationship', 'subscriber_first', 'subscriber_last'))):
        return False
    records = [row for row in source.get('coverage_records') or []
               if isinstance(row, dict) and row.get('status', '').casefold() == 'active'
               and (not (row.get('period') or {}).get('start') or str(row['period']['start'])[:10] <= day)
               and (not (row.get('period') or {}).get('end') or day <= str(row['period']['end'])[:10])]
    if len(records) != 2:
        return False
    selected = next((row for row in records if row.get('id') == coverage['coverage_id']), None)
    other = next((row for row in records if row.get('id') != coverage['coverage_id']), None)
    return bool(selected and other and type(selected.get('order')) is int
                and type(other.get('order')) is int and selected['order'] < other['order']
                and _api.stedi_discovery.normalized(selected.get('member_id')) ==
                    _api.stedi_discovery.normalized(coverage['member_id']))


def _prepare_independent_ecw_check(result: dict, coverage: dict, source: dict, day: str) -> bool:
    card_check = result['card_check']
    if not _independent_ecw_policy_check(card_check, coverage, source, day):
        return False
    card_check['independent_ecw_check'] = True
    result['issues'].append(
        'The saved card differs from the selected first eCW policy. Checking that eCW member ID independently; the card discrepancy remains for review.')
    return True


def _card_matches_other_ecw_coverage(fields: dict, source: dict, service_date: str) -> bool:
    """A different selected policy cannot hide one exact, active eCW card match."""
    normalized = _api.stedi_discovery.normalized
    if not service_date or not all(fields.get(key) for key in ('member_id', 'group_number', 'payer')):
        return False
    matches = [row for row in source.get('coverage_records') or []
               if row.get('id') and row['id'] != source.get('coverage_id')
               and str(row.get('status') or '').casefold() == 'active'
               and (not (row.get('period') or {}).get('start') or
                    str(row['period']['start'])[:10] <= service_date)
               and (not (row.get('period') or {}).get('end') or
                    service_date <= str(row['period']['end'])[:10])
               and normalized(row.get('member_id')) == normalized(fields['member_id'])
               and normalized(row.get('group_number')) == normalized(fields['group_number'])
               and any(normalized(payer) == normalized(fields['payer'])
                       for payer in row.get('payer') or [])]
    return len(matches) == 1


def _nm_0006_card_reference(card: dict, fields: dict, source: dict, day: str,
                            name_matches: bool, dob_matches: bool, card_dob: str | None) -> bool:
    """Bind a public plan reference to one card and matching eCW labels, not eligibility."""
    rule = published_plan_benefits.UHC_NM_0006_2026
    if (card.get('reference_only') or card.get('count') not in {1, 2}
            or not source.get('_patient_id') or (fields.get('member_name') and not name_matches)
            or card_dob and not dob_matches
            or fields.get('cms_plan_id') != 'H2406-091'
            or fields.get('plan_name') != 'AARP Medicare Advantage from UHC NM-0006 (PPO)'
            or fields.get('group_number') != '90833' or fields.get('payer_id') != 'LIFE1'
            or not rule['effective_from'] <= day <= rule['effective_to']):
        return False
    normalized = _api.stedi_discovery.normalized
    member = normalized(fields.get('member_id'))
    records = [row for row in source.get('coverage_records') or []
               if row.get('status', '').casefold() == 'active'
               and (not (row.get('period') or {}).get('start') or str(row['period']['start'])[:10] <= day)
               and (not (row.get('period') or {}).get('end') or day <= str(row['period']['end'])[:10])]
    if len(records) not in {1, 2} or len(records) != source.get('active_coverages'):
        return False
    for row in records:
        base = normalized(row.get('member_id'))
        payers = row.get('payer') or []
        if (not base or not (member == base or
                            len(member) == len(base) + 2 and member.startswith(base) and member[-2:].isdigit())
                or normalized(row.get('group_number')) not in {'', '90833'}
                or not any('optum' in normalized(payer) or 'unitedhealth' in normalized(payer)
                           for payer in payers)):
            return False
    return True


def _compare_card_hints(card: dict, inputs: dict, source: dict) -> dict:
    """Fill absent eCW inquiry fields only when OCR names the linked patient/policy."""
    status = card['status']
    result = {'status': status, 'source': card.get('source'), 'reference_only': card.get('reference_only', False),
              'failure_reason': card.get('failure_reason'), 'fields_added': [], 'conflicts': [],
              'differences': [], 'alternative_supported': False}
    if status != 'read':
        return result
    fields = card['fields']
    if (fields.get('supplementary_plan') and _api.stedi_payers.original_medicare_record(
            str(source.get('payer') or ''), str(source.get('plan') or ''))):
        # A Medigap card describes secondary coverage; its ID cannot replace the Medicare MBI.
        result.update(status='unverified', supplementary_plan=fields['supplementary_plan'])
        return result
    if not fields.get('member_id') and not card.get('reference_only'):
        result['status'] = 'unverified'
        return result
    payer_difference = bool(source.get('payer') and fields.get('payer') and
        _api.stedi_discovery.normalized(source['payer']) != _api.stedi_discovery.normalized(fields['payer']) and
        not (fields['payer'].casefold() == 'humana' and source['payer'].casefold() == 'humana health plan'))
    if payer_difference:
        result['differences'].append('payer_name')
        result['payer_comparison'] = {'ecw': source['payer'], 'card': fields['payer']}
    patient = inputs.get('patient') or {}
    subscriber = inputs.get('subscriber') or {}
    name_matches = any(_api.stedi_discovery.card_name_matches(fields.get('member_name'), person.get(first), person.get(last))
                       for person, first, last in ((patient, 'patient_first_name', 'patient_last_name'),
                                                   (subscriber, 'firstName', 'lastName')))
    expected_dobs = {_api.insurance_identity.birth_date(value) for value in
                     (patient.get('patient_birth_date'), subscriber.get('birthDate')) if value}
    card_dob = _api.insurance_identity.birth_date(fields['birth_date']) if fields.get('birth_date') else None
    dob_matches = bool(card_dob and card_dob in expected_dobs)
    group_matches = bool(inputs.get('group_number') and fields.get('group_number') and
                         _api.stedi_discovery.normalized(inputs['group_number']) == _api.stedi_discovery.normalized(fields['group_number']))
    member_matches = bool(inputs.get('member_id') and
        _api.stedi_discovery.normalized(inputs['member_id']) == _api.stedi_discovery.normalized(fields.get('member_id')))
    patient_bound = bool(card.get('count') in {1, 2} and source.get('_patient_id') and
                         source.get('coverage_id') and source.get('active_coverages') == 1)
    if (patient_bound and member_matches and group_matches and not card.get('reference_only')
            and fields.get('office_visit_copay_pair')):
        result['office_visit_copay_pair'] = fields['office_visit_copay_pair']
    base, extended = sorted((_api.stedi_discovery.normalized(inputs.get('member_id')),
                             _api.stedi_discovery.normalized(fields.get('member_id'))), key=len)
    cigna_suffix_card = bool(patient_bound and name_matches and (not card_dob or dob_matches)
        and _api.re.search(r'\bCigna\b', str(source.get('payer') or ''), _api.re.I)
        and str(fields.get('payer') or '').casefold() == 'cigna'
        and len(base) == 9 and len(extended) == 11 and extended.startswith(base)
        and extended[-2:].isdigit())
    for field in ('member_id', 'group_number'):
        if (inputs.get(field) and fields.get(field)
                and _api.stedi_discovery.normalized(inputs[field]) != _api.stedi_discovery.normalized(fields[field])
                and not (field == 'member_id' and cigna_suffix_card)):
            result['conflicts'].append(field)
    if (patient_bound and member_matches and name_matches and (not card_dob or dob_matches)
            and not result['conflicts'] and not payer_difference and not card.get('reference_only')
            and fields.get('provider_service_phone')):
        result['provider_service_phone'] = fields['provider_service_phone']
    phcs_hpi_card = bool(patient_bound and member_matches and name_matches and
        (not card_dob or dob_matches) and not result['conflicts'] and
        _api.re.match(r'^\s*(?:PHCS|MultiPlan)\b', str(source.get('payer') or ''), _api.re.I) and
        fields.get('payer') == 'Health Plans Incorporated')
    result['patient_name_matches'] = bool(patient_bound and name_matches and (not card_dob or dob_matches))
    if _nm_0006_card_reference(card, fields, source, str(inputs.get('service_date') or ''),
                              name_matches, dob_matches, card_dob):
        rule = published_plan_benefits.UHC_NM_0006_2026
        result['published_inn_specialist_copay_cents'] = rule['in_network_office_specialist_copay_cents']
        result['published_oon_specialist_copay_cents'] = rule['out_of_network_office_specialist_copay_cents']
        result['published_oon_source_url'] = rule['url']
    if result['patient_name_matches'] and fields.get('cms_plan_id'):
        result['cms_plan_id'] = fields['cms_plan_id']
        result['plan_name'] = fields.get('plan_name')
    tier1 = _api.re.fullmatch(r'\$(\d{1,4})', str(fields.get('specialist_tier1_copay') or ''))
    nontier1 = _api.re.fullmatch(r'\$(\d{1,4})', str(fields.get('specialist_nontier1_copay') or ''))
    if (patient_bound and (member_matches or cigna_suffix_card)
            and (group_matches or not inputs.get('group_number')) and fields.get('group_number') and name_matches
            and (not card_dob or dob_matches) and not result['conflicts'] and not result['differences']
            and _api.re.search(r'\bCigna\b', str(source.get('payer') or ''), _api.re.I)
            and str(fields.get('payer') or '').casefold() == 'cigna' and tier1 and nontier1):
        result['cigna_card_reference'] = {
            'tier1_specialist_copay_cents': int(tier1[1]) * 100,
            'nontier1_specialist_copay_cents': int(nontier1[1]) * 100,
            'in_network_coinsurance_split': fields.get('in_network_coinsurance_split'),
            'specialist_referral_note': fields.get('specialist_referral_note'),
        }
    if card.get('reference_only'):
        result['status'] = 'unverified'
        return result
    candidate = _api.stedi_discovery.card_candidate({**fields, 'payer': fields.get('payer') or source.get('payer')}, inputs, source)
    cigna_card_policy = bool(card.get('count') == 1 and source.get('_patient_id')
        and source.get('coverage_id') and name_matches
        and (dob_matches or not card_dob and fields.get('group_number'))
        and str(fields.get('payer') or '').casefold() == 'cigna'
        and fields.get('member_id'))
    alternate_ecw_policy = bool(card.get('count') in {1, 2} and source.get('_patient_id')
        and name_matches and (not card_dob or dob_matches) and
        _card_matches_other_ecw_coverage(fields, source, str(inputs.get('service_date') or '')))
    printed_copay = _api.re.fullmatch(r'\$\s*(\d{1,4})(?:\.(\d{2}))?', str(fields.get('specialist_copay') or ''))
    if (patient_bound and member_matches and name_matches and (not card_dob or dob_matches)
            and not result['conflicts'] and printed_copay):
        result['office_copay_cents'] = int(printed_copay[1]) * 100 + int(printed_copay[2] or 0)
    group_only_alternative = bool(patient_bound and member_matches and name_matches
        and (not card_dob or dob_matches) and result['conflicts'] == ['group_number']
        and not result['differences'] and fields.get('group_number') and source.get('payer'))
    umr_choice_plus_candidate = bool(patient_bound and member_matches and name_matches
        and (not card_dob or dob_matches) and fields.get('payer') == 'UMR'
        and _api.re.search(r'\b(?:united\s*health\s*care|uhc)\b', str(source.get('payer') or ''), _api.re.I)
        and result['conflicts'] == ['group_number']
        and result['differences'] == ['payer_name'] and fields.get('group_number'))
    result['alternative_supported'] = bool(candidate and name_matches and
        (not card_dob or dob_matches) and not phcs_hpi_card and (
            cigna_card_policy or alternate_ecw_policy or group_only_alternative
            or umr_choice_plus_candidate or patient_bound and (
                bool(result['conflicts']) and dob_matches and group_matches or
                payer_difference and member_matches and (group_matches or dob_matches))))
    if result['alternative_supported']:
        result['alternative_fingerprint'] = _api.hashlib.sha256(_api.json.dumps(fields, sort_keys=True).encode()).hexdigest()
        result['cigna_card_policy'] = cigna_card_policy
        if group_only_alternative:
            result['group_only_alternative'] = True
        if umr_choice_plus_candidate:
            result['umr_choice_plus_candidate'] = True
            if printed_copay:
                result['card_specialist_copay_cents'] = int(printed_copay[1]) * 100 + int(printed_copay[2] or 0)
    if result['conflicts']:
        result['status'] = 'conflict'
        return result
    if cigna_suffix_card and fields.get('group_number') and not inputs.get('group_number'):
        inputs['group_number'] = fields['group_number']
        result['fields_added'].append('group_number')
        result['status'] = 'filled_missing'
        return result
    if not candidate:
        result['status'] = 'unverified'
        result['differences'].append('member_name_or_birth_date')
        return result
    if payer_difference and result['alternative_supported']:
        result['status'] = 'conflict'
        return result
    for field in ('member_id', 'group_number'):
        if not inputs.get(field) and fields.get(field):
            inputs[field] = fields[field]
            result['fields_added'].append(field)
    if (not source.get('payer') or phcs_hpi_card) and fields.get('payer'):
        if phcs_hpi_card:
            result['network_label'] = source['payer']
        source['payer'] = fields['payer']
        source['payer_source'] = 'card_ocr'
        if phcs_hpi_card:
            source['payer_identifiers'] = []
        result['fields_added'].append('payer')
    if 'member_id' in result['fields_added']:
        source['subscriber_evidence'] = {**(source.get('subscriber_evidence') or {}), 'member_id_source': 'card_ocr'}
    if fields.get('birth_date') and not (inputs.get('subscriber') or {}).get('birthDate'):
        subscriber = inputs.get('subscriber') or {}
        if _api.stedi_discovery.card_name_matches(fields.get('member_name'), subscriber.get('firstName'), subscriber.get('lastName')):
            subscriber['birthDate'] = fields['birth_date']
            inputs['subscriber'] = subscriber
            result['fields_added'].append('subscriber_birth_date')
    result['status'] = 'filled_missing' if result['fields_added'] else 'matched'
    if fields.get('cms_plan_id'):
        result['cms_plan_id'] = fields['cms_plan_id']
        result['plan_name'] = fields.get('plan_name')
    return result


def card_candidate_for_recovery(fields: dict, context: dict) -> dict | None:
    """For a sole group conflict, route an issuer-unlabeled card through its linked eCW payer."""
    source = context['source']
    check = (context.get('result') or {}).get('card_check') or {}
    if check.get('group_only_alternative') is True:
        fields = {**fields, 'payer': fields.get('payer') or source.get('payer')}
    return _api.stedi_discovery.card_candidate(fields, context['inputs'], source)


async def _recover_card(case: dict, session: dict, provider: dict) -> bool:
    """Read patient-bound stored/eCW cards once; OCR is never benefit evidence."""
    context, recovery = case['previsit_context'], case['previsit_discovery']
    patient_id = context['source'].get('_patient_id')
    if recovery.get('card_status'):
        return False
    recovery['card_status'] = 'reading'
    case.update(await _api.run_in_threadpool(_api._save, case, session, 'coverage-card-started'))
    _api._recovery_event(case, session, 'insurance_card', 'started')
    unavailable = False
    count = 0
    try:
        card = await _api._read_card_hints(session, patient_id)
        count = card.get('count', 0)
        recovery['card_status'] = card['status']
        unavailable = card['status'] == 'unavailable'
        if unavailable:
            recovery['card_failure_reason'] = card.get('failure_reason') or 'card_unavailable'
        if card.get('reference_only'):
            recovery['card_status'] = 'unverified'
        elif card['status'] == 'read':
            fields, evidence = card['fields'], card['evidence']
            if (recovery.get('card_conflict') and
                    _api.hashlib.sha256(_api.json.dumps(fields, sort_keys=True).encode()).hexdigest() != recovery.get('card_fingerprint')):
                recovery.update(card_status='changed', request_state='complete', outcome='review_needed',
                                reason_code='card_changed_before_check')
                return True
            _api._recovery_event(case, session, 'card_download', 'complete', count=count)
            _api._recovery_event(case, session, 'card_ocr', 'complete', count=len(fields))
            recovery['card_evidence'] = evidence
            item = card_candidate_for_recovery(fields, context)
            if item:
                payload = {'items': [item]}
                key = await _api.run_in_threadpool(_api.object_store.put_staff_document, session['practice_id'], case['id'],
                    'card-coverage-hints.json', _api.json.dumps(payload).encode(), 'application/json')
                recovery.update(card_status='read', card_object_key=key,
                    candidates=_api.stedi_discovery.candidates(payload, context['inputs'], context['source']))
                recovery['card_candidates'] = recovery['candidates']
                if (len(recovery['candidates']) == 1 and
                        (context['source'].get('active_coverages', 0) <= 1 or
                         (context.get('result') or {}).get('card_check', {}).get('cigna_card_policy') is True or
                         _card_matches_other_ecw_coverage(fields, context['source'],
                             str(context['inputs'].get('service_date') or '')) or
                         (context.get('result') or {}).get('card_check', {}).get('saved_policy_support')
                             == 'prior_patient_bound_271_for_fresh_check')):
                    recovery.update(selected_candidate_id=recovery['candidates'][0]['id'], stage='eligibility',
                                    request_state='pending', evidence_source='insurance_card')
                    case.update(await _api.run_in_threadpool(_api._save, case, session, 'coverage-card-eligibility-pending'))
                    recovery = case['previsit_discovery']
                    await _api._recheck_discovery_candidate(case, session, provider, discovery_payload=payload, inquiry_only=True)
                    if recovery.get('card_conflict') or recovery.get('outcome') == 'recovered' or recovery.get('request_state') == 'indeterminate':
                        return True
            recovery['card_status'] = 'read_no_verified_policy'
    except (_api.ecw_backend.EcwBackendError, _api.httpx.HTTPError, TimeoutError, ValueError, _api.HTTPException, _api.golden.OCRServiceError) as exc:
        unavailable = True
        recovery['card_status'] = 'unavailable'
        recovery['card_failure_reason'] = 'card_read_timeout' if isinstance(exc, (TimeoutError, _api.httpx.TimeoutException)) else 'card_unavailable'
    if recovery.get('card_status') == 'reading':
        recovery['card_status'] = 'not_found'
    _api._recovery_event(case, session, 'insurance_card', 'unavailable' if unavailable else 'complete',
                    reason=recovery['card_status'], count=count)
    recovery.update(request_state='pending', stage='discovery', outcome=None, selection_error=None,
                    candidates=[], selected_candidate_id=None, evidence_source='stedi_discovery')
    case.update(await _api.run_in_threadpool(_api._save, case, session, 'coverage-card-finished'))
    return False


def _recovery_stopped(case: dict) -> bool:
    recovery = case['previsit_discovery']
    return recovery.get('outcome') == 'recovered' or recovery.get('request_state') == 'indeterminate'


def _request_ip_chain(request: _api.Request) -> str | None:
    """Preserve upstream HETS traceability privately, never in public results."""
    forwarded = request.headers.get('x-forwarded-for', '')
    if len(forwarded) > 2048:
        return None
    try:
        hops = [str(_api.ipaddress.ip_address(part.strip())) for part in forwarded.split(',') if part.strip()]
        if request.client:
            peer = str(_api.ipaddress.ip_address(request.client.host))
            if peer not in hops:
                hops.append(peer)
        return ', '.join(hops) if 0 < len(hops) <= 20 else None
    except ValueError:
        return None


async def _recover_saved_policy(case: dict, session: dict, provider: dict, *, allow_query: bool = True) -> None:
    """Reuse protected evidence only from explicitly linked patient records."""
    context, recovery = case['previsit_context'], case['previsit_discovery']
    if recovery.get('steps', {}).get('saved_policy') or context['source'].get('active_coverages', 0) > 1:
        return
    recovery.setdefault('steps', {})['saved_policy'] = 'not_found'
    rows = await _api.run_in_threadpool(_api.store.patient_checks, session['practice_id'], session['patient_id'])
    policies = {}
    for row in rows[:10]:
        old = row['case']
        if old.get('id') == case['id'] or (old.get('previsit') or {}).get('request_state') != 'complete':
            continue
        key = old.get('previsit_raw_object_key')
        if not key:
            continue
        try:
            item = _api.json.loads(await _api.run_in_threadpool(_api.object_store.get_object_bytes, key))
            identity = _api.stedi_discovery.candidate_identity(item, context['inputs'])
            payer = item.get('payer') or {}
            if not identity or not (payer.get('name') or payer.get('lastName')):
                continue
            if context['inputs'].get('member_id') and _api.stedi_discovery.normalized(identity['member_id']) != _api.stedi_discovery.normalized(context['inputs']['member_id']):
                continue
            # Retain distinct policies; never choose the newest policy as primary.
            token = (str(payer.get('payorIdentification') or payer.get('name') or payer.get('lastName')),
                     identity['member_id'])
            policies.setdefault(token, (old, item))
        except (ValueError, TypeError, KeyError):
            continue
    if len(policies) != 1:
        recovery['steps']['saved_policy'] = 'multiple_policies' if policies else 'not_found'
        _api._recovery_event(case, session, 'saved_policy', 'complete', count=len(policies))
        return
    old, item = next(iter(policies.values()))
    previous = old.get('previsit_context') or {}
    old_source = previous.get('source') or {}
    expected_npi = provider.get('rendering_npi') or provider.get('billing_npi')
    previous_npi = (old_source.get('rendering_provider') or {}).get('npi') or (old_source.get('billing_provider') or {}).get('npi')
    try:
        fresh = _api.datetime.fromisoformat(old['previsit']['checked_at']) + _api.timedelta(hours=24) > _api.datetime.now(_api.timezone.utc)
    except (KeyError, TypeError, ValueError):
        fresh = False
    reusable = (fresh and expected_npi == previous_npi and previous.get('inputs', {}).get('service_date') == context['inputs']['service_date']
        and old['previsit'].get('requested_service_types') == _api._previsit_service_types(context['inputs'])
        and not _api.visit_estimate.reconcile_eligibility(context['source'].get('saved_eligibility') or {},
            old['previsit'].get('benefits') or {}, old['previsit'].get('checked_at'))['requires_review']
        and previous.get('payer_id') and _api.stedi_discovery.automatic_match(item, context['inputs'], context['source']))
    recovery.update(evidence_source='saved_payer_response', route_source='returned_policy')
    if reusable:
        recovery['eligibility_object_key'] = old['previsit_raw_object_key']
        await _api._accept_recovered_coverage(case, session, item,
            {'stediId': previous['payer_id'], 'displayName': (item.get('payer') or {}).get('name')},
            _api._discovered_coverage(context['inputs'], context['source'], item))
        recovery['steps']['saved_policy'] = 'reused'
    elif allow_query:
        recovery['candidates'] = _api.stedi_discovery.candidates({'items': [item]}, context['inputs'])
        if recovery['candidates']:
            recovery['selected_candidate_id'] = recovery['candidates'][0]['id']
            recovery['steps']['saved_policy'] = 'rechecked'
            await _api._recheck_discovery_candidate(case, session, provider, discovery_payload={'items': [item]})
    else:
        recovery['steps']['saved_policy'] = 'needs_current_eligibility'
    _api._recovery_event(case, session, 'saved_policy', recovery['steps']['saved_policy'], count=1)
