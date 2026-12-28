"""Read patient-bound insurance card hints for recovery."""
from __future__ import annotations

import hashlib
from datetime import datetime

from app.insurance.ecw.ecw_card_packets import inspect_card_in_worker
from app.insurance.ecw.ecw_fields import _period_contains


async def select_visit_card(card: dict, inputs: dict, source: dict) -> dict:
    """Keep each upload separate and use the newest match to the selected visit policy."""
    from app.api.routers import commercial_estimator as api
    from app.api.routers.staff import inspect_file
    from app.insurance import v1_sources

    uploads = card.pop('_uploads', [])
    if not uploads or not source.get('_patient_id') or not source.get('coverage_id'):
        return card
    active = [row for row in source.get('coverage_records') or []
              if row.get('status') == 'active' and _period_contains(row, inputs['service_date'])]
    selected = [row for row in active if row.get('id') == source['coverage_id']]
    if len(selected) != 1 or len(active) != source.get('active_coverages'):
        return card
    norm = api.stedi_discovery.normalized
    member = norm(selected[0].get('member_id'))
    payer = norm(source.get('payer'))
    if not member or not payer or member != norm(inputs.get('member_id')):
        return card
    policies = [row for row in active if norm(row.get('member_id')) == member
                and any(norm(name) == payer for name in row.get('payer') or [])]
    if policies != selected:
        return card
    matches = []
    for created, contents in uploads:
        try:
            pages = []
            for content in contents:
                await inspect_card_in_worker(inspect_file, content)
                extracted = await inspect_card_in_worker(v1_sources.read_pages, content, 2,
                                                        local_ocr_mode='6', high_resolution_card=True)
                pages.extend((len(pages) + 1, text) for _, text in extracted)
            fields, evidence = v1_sources.card_fields(pages)
        except (ValueError, api.HTTPException, api.golden.OCRServiceError, api.golden.GoldenCaseError):
            return card
        if norm(fields.get('payer')) != payer or norm(fields.get('member_id')) != member:
            continue
        if inputs.get('group_number') and norm(fields.get('group_number')) != norm(inputs['group_number']):
            continue
        candidate = api.stedi_discovery.card_candidate(fields, inputs, source)
        if not candidate or not api.stedi_discovery.card_name_matches(
                fields.get('member_name'), candidate['subscriber']['firstName'], candidate['subscriber']['lastName']):
            continue
        if candidate.get('dependent') and not (source.get('subscriber_evidence') or {}).get('patient_linked'):
            continue
        matches.append((created, {'status': 'read', 'source': 'clinicforce_card', 'count': len(contents),
                                  'selected_visit_policy': True,
                                  'fields': fields, 'evidence': evidence, 'reference_only': False}))
    if len(matches) == 1:
        return matches[0][1]
    if matches and all(created for created, _ in matches):
        matches.sort(key=lambda match: match[0], reverse=True)
        if matches[0][0] != matches[1][0]:
            return matches[0][1]
    return card


def _latest_ecw_card_set(cards: list[dict]) -> list[dict]:
    """Select the newest document when eCW dates order the returned card sets."""
    if len(cards) < 2:
        return cards
    dated = []
    for card in cards:
        document_date = str(card.get('_document_date'))
        try:
            created = datetime.fromisoformat(document_date.replace('Z', '+00:00'))
        except ValueError:
            return cards
        if created.tzinfo is None or not card.get('id'):
            return cards
        dated.append((created, card))
    latest_date = max(created for created, _ in dated)
    latest = [card for created, card in dated if created == latest_date]
    documents = {card['id'].split(':', 1)[0] for card in latest}
    return latest if len(documents) == 1 else cards


async def _read_card_hints(session: dict, patient_id: str | None, *, allow_pending_reference: bool = False, find_plan_id: bool = False) -> dict:
    """Read one patient-bound card set; OCR fields are inquiry hints, not benefits."""
    from app.api.routers import commercial_estimator as _api
    from app.insurance import v1_sources
    from app.api.routers.staff import inspect_file
    contents = []
    source = None
    reference_only = False
    submitted_member_id = None
    try:
        intakes = await _api.run_in_threadpool(_api.staff_store.patient_card_intakes, session['practice_id'], session['patient_id'])
        card_intakes = [intake for intake in intakes if intake.get('documents')]
        if len(card_intakes) > 1:
            if len(card_intakes) > (4 if allow_pending_reference else 2):
                return {'status': 'multiple_cards', 'fields': {}, 'count': 0}
            fingerprints = set()
            members = set()
            uploads = []
            for intake in card_intakes:
                docs = intake['documents']
                if len(docs) > 2 or any(not doc.get('object_key') or doc.get('size_bytes', 0) > 10_000_000 for doc in docs):
                    return {'status': 'multiple_cards', 'fields': {}, 'count': 0}
                members.add(_api.stedi_discovery.normalized((intake.get('fields') or {}).get('member_id')))
                data = [await _api.run_in_threadpool(_api.object_store.get_object_bytes, doc['object_key']) for doc in docs]
                fingerprints.add(tuple(sorted(hashlib.sha256(content).digest() for content in data)))
                if len(members) > 1 or (len(fingerprints) > 1 and not allow_pending_reference):
                    return {'status': 'multiple_cards', 'fields': {}, 'count': 0}
                uploads.append((intake.get('created_at'), data))
                if not contents:
                    contents = data
            if len(fingerprints) > 1:
                return {'status': 'multiple_cards', 'fields': {}, 'count': 0, '_uploads': uploads}
            card_intakes = card_intakes[:1]
        pending = [] if card_intakes or not allow_pending_reference else await _api.run_in_threadpool(
            _api.staff_store.patient_pending_card_references, session['practice_id'], session['patient_id'])
        if len(pending) > 1:
            return {'status': 'multiple_cards', 'fields': {}, 'count': 0}
        reference_only = bool(pending)
        docs = card_intakes[0]['documents'] if card_intakes else pending[0]['documents'] if pending else []
        selected_intake = card_intakes[0] if card_intakes else pending[0] if pending else {}
        submitted_member_id = (selected_intake.get('fields') or {}).get('member_id')
        if len(docs) > 2:
            return {'status': 'multiple_cards', 'fields': {}, 'count': 0}
        if not contents:
            for doc in docs:
                if doc.get('size_bytes', 0) <= 10_000_000 and doc.get('object_key'):
                    contents.append(await _api.run_in_threadpool(_api.object_store.get_object_bytes, doc['object_key']))
        if contents:
            source = 'patient_upload_pending' if reference_only else 'clinicforce_card'
        elif patient_id:
            source = 'ecw_card'
            cards = await _api.asyncio.wait_for(_api.ecw_backend.insurance_cards(patient_id, include_bytes=True), timeout=35)
            cards = _latest_ecw_card_set(cards)
            if len(cards) > 2:
                if len(cards) > 4:
                    return {'status': 'multiple_cards', 'fields': {}, 'count': len(cards)}
                prepared = []
                for item in cards:
                    data = item.get('_content')
                    if not isinstance(data, bytes) or len(data) > 10_000_000:
                        return {'status': 'unavailable', 'fields': {}, 'count': len(cards),
                                'failure_reason': 'card_unavailable'}
                    await inspect_card_in_worker(inspect_file, data)
                    pages = await inspect_card_in_worker(v1_sources.read_pages, data, 2)
                    fields, evidence = v1_sources.card_fields(pages)
                    prepared.append((data, fields, evidence))
                complete = [(data, fields, evidence) for data, fields, evidence in prepared
                            if all(fields.get(key) for key in ('member_name', 'member_id', 'group_number', 'payer'))]
                if len(complete) != 1:
                    return {'status': 'multiple_cards', 'fields': {}, 'count': len(cards)}
                selected, fields, evidence = complete[0]
                norm = _api.stedi_discovery.normalized
                for data, other, _ in prepared:
                    if data is selected:
                        continue
                    if any(other.get(key) and norm(other[key]) != norm(fields[key])
                           for key in ('member_id', 'group_number', 'member_name')):
                        return {'status': 'multiple_cards', 'fields': {}, 'count': len(cards)}
                    payer = str(other.get('payer') or '').casefold()
                    if payer and payer != str(fields['payer']).casefold() and not (
                            fields['payer'] == 'UMR' and payer == 'unitedhealthcare'):
                        return {'status': 'multiple_cards', 'fields': {}, 'count': len(cards)}
                    if (other.get('specialist_copay') and fields.get('specialist_copay')
                            and other['specialist_copay'] != fields['specialist_copay']):
                        return {'status': 'multiple_cards', 'fields': {}, 'count': len(cards)}
                return {'status': 'read', 'fields': fields, 'evidence': evidence, 'count': 1,
                        'source': 'ecw_card', 'source_document_count': len(cards)}
            for card in cards:
                data = card.get('_content')
                if not isinstance(data, bytes):
                    raise ValueError('eCW card content was not returned')
                contents.append(data)
            if contents:
                source = 'ecw_card'
        if not contents:
            return {'status': 'not_found', 'fields': {}, 'count': 0, 'source': source,
                    'failure_reason': 'ecw_no_matching_card_document' if patient_id else 'ecw_patient_unlinked'}
        if any(len(content) > 10_000_000 for content in contents):
            return {'status': 'unavailable', 'fields': {}, 'count': len(contents), 'failure_reason': 'card_too_large'}
        for content in contents:
            await inspect_card_in_worker(inspect_file, content)
        fields, evidence, _ = await _api.asyncio.wait_for(inspect_card_in_worker(v1_sources.read_card_fields, contents, **({"find_plan_id": True} if find_plan_id else {})), timeout=35)
        if submitted_member_id and not fields.get('member_id') and not v1_sources.pharmacy_heading(str(submitted_member_id)):
            fields['member_id'] = submitted_member_id
        return {'status': 'read', 'fields': fields, 'evidence': evidence, 'count': len(contents),
                'source': source, 'reference_only': reference_only}
    except (_api.ecw_backend.EcwBackendError, _api.httpx.HTTPError, TimeoutError, _api.asyncio.TimeoutError,
            ValueError, _api.HTTPException,
            _api.golden.OCRServiceError, _api.golden.GoldenCaseError) as exc:
        return {'status': 'unavailable', 'fields': {}, 'count': len(contents),
                'failure_reason': 'card_read_timeout' if isinstance(exc, (TimeoutError, _api.asyncio.TimeoutError, _api.httpx.TimeoutException)) else 'card_unavailable'}
