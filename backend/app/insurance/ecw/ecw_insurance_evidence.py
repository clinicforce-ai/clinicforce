"""Read saved eligibility, claims and insurance card evidence from eCW."""
from __future__ import annotations

import base64
import asyncio
import re
from datetime import datetime, timezone
from types import ModuleType
from typing import Any
from urllib.parse import urljoin

import httpx
import fitz

from app.insurance import golden
from app.insurance.ecw.ecw_card_packets import (CARD_INSPECTION_LOCK, compact_card_packet, generic_priority,
    insurance_document_hint, scanned_card_pages)
from app.insurance.ecw.ecw_card_vision import visual_card_pages
from app.insurance.ecw.ecw_fields import _concept_labels, _name, _norm, _reference
from app.insurance.ecw.ecw_coverage import saved_eligibility_summary

async def fetch_claim_identifiers(backend: ModuleType, source: dict, *, transport: httpx.AsyncBaseTransport | None = None) -> list[str]:
    """Correlate remittances to this eCW patient, including same-name dependents."""
    if not source.get('_patient_id'):
        return []
    try:
        client_id, issuer = backend.settings()
        async with httpx.AsyncClient(timeout=8, follow_redirects=False, transport=transport) as client:
            token = await backend._access_token(client, client_id, issuer, backend.SCOPES + ('system/Claim.read',))
            rows, _, _ = await backend._optional_search(client, issuer, token, 'Claim', {'patient': source['_patient_id']}, timeout_seconds=8)
        return list({str(item['value']) for row in rows
                     if _reference(row.get('patient')) == 'Patient/' + source['_patient_id']
                     and row.get('status') not in {'cancelled', 'entered-in-error'}
                     for item in row.get('identifier', []) if item.get('value')})
    except (backend.EcwBackendError, httpx.HTTPError):
        return []

async def fetch_saved_eligibility(backend: ModuleType, source: dict, service_date: str, *, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """Read optional saved evidence without letting missing scopes block a visit."""
    fallback = {'status': 'check_with_stedi', 'message': 'The saved eCW check could not be read through this connection. Use Stedi verification; ask the eCW administrator to review saved eligibility access if this persists.'}
    if not source.get('_patient_id') or not source.get('coverage_id'):
        return {**fallback, 'message': 'Match an eCW patient and policy before reading saved eligibility. Continue with Stedi coverage recovery.'}
    try:
        client_id, issuer = backend.settings()
        async with httpx.AsyncClient(timeout=backend.SEARCH_TIMEOUT_SECONDS, follow_redirects=False, transport=transport) as client:
            token = await backend._access_token(client, client_id, issuer, ('system/CoverageEligibilityResponse.read',),
                                                required_resource='CoverageEligibilityResponse')
            rows = await backend._search(client, issuer, token, 'CoverageEligibilityResponse', {'patient': source['_patient_id']})
        primary = saved_eligibility_summary(rows, source['_patient_id'], source['coverage_id'], service_date)
        primary['other_coverages'] = {row['id']: {k: v for k, v in
            saved_eligibility_summary(rows, source['_patient_id'], row['id'], service_date).items()
            if not k.startswith('_')}
            for row in source.get('coverage_records', []) if row.get('id') and row['id'] != source['coverage_id']}
        return primary
    except backend.EcwBackendError as exc:
        reason = exc.reason_code
        if reason == 'ecw_resource_not_advertised':
            return {**fallback, 'reason_code': reason,
                    'message': 'This eCW FHIR endpoint does not advertise saved eligibility responses. Ask the eCW administrator whether CoverageEligibilityResponse access can be enabled; use the separate Stedi benefits already returned.'}
        if reason == 'oauth_invalid_scope':
            return {**fallback, 'reason_code': reason,
                    'message': 'eCW rejected the saved-eligibility read scope. Ask the eCW administrator to grant CoverageEligibilityResponse read access; use the separate Stedi benefits already returned.'}
        if reason in {'oauth_unauthorized_client', 'oauth_invalid_client'}:
            return {**fallback, 'reason_code': reason,
                    'message': 'eCW rejected this backend app for saved eligibility. Ask the eCW administrator to check app activation and credentials; use the separate Stedi benefits already returned.'}
        return {**fallback, 'reason_code': reason or 'ecw_saved_eligibility_unavailable'}
    except httpx.HTTPError:
        return {**fallback, 'reason_code': 'ecw_saved_eligibility_transport_error'}

async def probe_saved_eligibility(backend: ModuleType, profile: dict[str, Any], *, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    """Read-only proof that eCW exposes saved eligibility evidence.

    It never submits a 270 or fetches document Binary content.  Access denial is
    a meaningful capability result, never silently treated as no evidence.
    """
    client_id, issuer = backend.settings()
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False, transport=transport) as client:
            token = await backend._access_token(client, client_id, issuer, ('system/Patient.read',))
            metadata = await backend._response_json(
                await client.get(f"{issuer}/metadata", params={"_format": "json"}, headers={"Accept": "application/fhir+json"}),
                "The eClinicalWorks capability statement is unavailable.",
            )
            resources = {str(row.get("type")) for rest in metadata.get("rest", []) if isinstance(rest, dict)
                         for row in rest.get("resource", []) if isinstance(row, dict) and row.get("type")}
            patients = await backend._search(client, issuer, token, "Patient", {
                "given": str(profile.get("patient_first_name") or ""),
                "family": str(profile.get("patient_last_name") or ""),
                "birthdate": str(profile.get("patient_birth_date") or ""),
            })
            matches = [row for row in patients if _norm(_name(row)[0]) == _norm(profile.get("patient_first_name"))
                       and _norm(_name(row)[1]) == _norm(profile.get("patient_last_name"))
                       and row.get("birthDate") == profile.get("patient_birth_date")]
            if len(matches) != 1 or not re.fullmatch(r"[A-Za-z0-9.\-]{1,200}", str(matches[0].get("id", ""))):
                raise backend.EcwBackendError("eClinicalWorks did not return exactly one confirmed patient for the saved-evidence probe.")
            patient_id = str(matches[0]["id"])
            result: dict[str, Any] = {
                "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "capability_resources": sorted(resources & {"CoverageEligibilityResponse", "DocumentReference", "Binary"}),
                "resources": {},
            }
            for resource in ("CoverageEligibilityResponse", "DocumentReference"):
                # One unsupported optional scope must not hide other authorized
                # evidence resources or report that the working app is rejected.
                if resource not in resources:
                    result['resources'][resource] = {'status': 'not_advertised', 'count': None}
                    continue
                try:
                    scopes = (f'system/{resource}.read',)
                    evidence_token = await backend._access_token(client, client_id, issuer, scopes)
                except backend.EcwBackendError as exc:
                    denied = {'status': 'scope_denied_or_unavailable', 'count': None}
                    if exc.reason_code in {'oauth_invalid_scope', 'oauth_unauthorized_client', 'oauth_invalid_client',
                                           'oauth_invalid_grant', 'oauth_unsupported_grant_type', 'oauth_invalid_request'}:
                        denied['reason_code'] = exc.reason_code
                    result['resources'][resource] = denied
                    continue
                response = await client.get(f"{issuer}/{resource}", params={"patient": patient_id},
                                            headers={"Authorization": f"Bearer {evidence_token}", "Accept": "application/fhir+json"})
                if response.status_code in {401, 403}:
                    result["resources"][resource] = {"status": "forbidden", "count": None}
                elif response.status_code == 404:
                    result["resources"][resource] = {"status": "not_supported_or_not_found", "count": None}
                elif response.is_error:
                    result['resources'][resource] = {'status': 'search_unavailable', 'count': None}
                else:
                    bundle = await backend._response_json(response, f"eClinicalWorks could not return {resource} evidence.")
                    result["resources"][resource] = {"status": "available", "count": sum(row.get('resourceType') == resource for row in backend._entries(bundle))}
                    if resource == 'DocumentReference':
                        card_result = result['resources'][resource]
                        try:
                            card_response = await client.get(f"{issuer}/DocumentReference",
                                params={"patient": patient_id, "type": "64290-0"},
                                headers={"Authorization": f"Bearer {evidence_token}", "Accept": "application/fhir+json"})
                            if card_response.status_code in {401, 403}:
                                card_result['insurance_card_status'] = 'forbidden'
                            elif card_response.status_code == 404:
                                card_result['insurance_card_status'] = 'not_supported_or_not_found'
                            elif card_response.is_error:
                                card_result['insurance_card_status'] = 'search_unavailable'
                            else:
                                card_bundle = await backend._response_json(card_response, 'eClinicalWorks insurance-card search failed.')
                                typed_cards = [row for row in backend._entries(card_bundle)
                                               if row.get('resourceType') == 'DocumentReference' and row.get('status') == 'current'
                                               and _reference(row.get('subject')) == f'Patient/{patient_id}'
                                               and isinstance(row.get('type'), dict)
                                               and any(isinstance(code, dict) and code.get('system') == 'http://loinc.org'
                                                       and code.get('code') == '64290-0'
                                                       for code in (row['type'].get('coding') or []))]
                                cards = [row for row in typed_cards
                                         if any(isinstance(item, dict) and isinstance(item.get('attachment'), dict)
                                                and item['attachment'].get('contentType') in
                                                {'image/png', 'image/jpeg', 'application/pdf'}
                                                and (item['attachment'].get('data') or item['attachment'].get('url'))
                                                for item in (row.get('content') or []))]
                                card_result.update(insurance_card_status=('available' if cards else
                                                   'no_readable_image' if typed_cards else 'not_returned'),
                                                   insurance_card_count=len(cards))
                        except (backend.EcwBackendError, httpx.HTTPError, TypeError):
                            card_result['insurance_card_status'] = 'search_unavailable'
                        if card_result.get('insurance_card_status') not in {'available', 'forbidden'}:
                            try:
                                discovered = await insurance_cards(backend, patient_id, transport=transport,
                                                                   metadata_only=True)
                            except (backend.EcwBackendError, httpx.HTTPError):
                                if card_result.get('insurance_card_status') == 'not_returned':
                                    card_result['insurance_card_status'] = 'search_unavailable'
                            else:
                                if discovered:
                                    card_result.update(insurance_card_status='available',
                                                       insurance_card_count=len(discovered))
    except httpx.HTTPError as exc:
        raise backend.EcwBackendError("eClinicalWorks is temporarily unavailable.") from exc
    return result

async def insurance_cards(backend: ModuleType, patient_id: str, *, document_id: str | None = None,
                          transport: httpx.AsyncBaseTransport | None = None,
                          metadata_only: bool = False, include_bytes: bool = False):
    """Read patient-bound cards, including content-verified generic patient documents."""
    def card_content(row: dict, content: dict) -> bool:
        document_type = row.get('type') or {}
        if (row.get('resourceType') != 'DocumentReference' or row.get('status') != 'current'
                or _reference(row.get('subject')) != 'Patient/' + patient_id
                or any(c.get('code') == '53245-7' for c in document_type.get('coding', []))):
            return False
        attachment = content.get('attachment') or {}
        label = ' '.join([str(row.get('description') or ''), *_concept_labels(document_type),
                          str(attachment.get('title') or '')])
        card_type = any(c.get('code') == '64290-0' and c.get('system') == 'http://loinc.org'
                        for c in document_type.get('coding', []))
        return (card_type or bool(re.search(r'\b(?:insurance|payer|member|health plan)\s*(?:id\s*)?card\b', label, re.I))) \
            and attachment.get('contentType') in {'image/png', 'image/jpeg', 'application/pdf'}

    client_id, issuer = backend.settings()
    async with httpx.AsyncClient(timeout=10, follow_redirects=False, transport=transport) as client:
        # Listing and inline cards need only DocumentReference. A denied Binary
        # scope must not hide otherwise accessible cards.
        token = await backend._access_token(client, client_id, issuer, ('system/DocumentReference.read',))
        # eCW's card and patient-document endpoints require the type parameter;
        # a patient-only search can return only CCDs and clinical notes.
        async def typed_documents(document_type: str):
            try:
                return await backend._search(client, issuer, token, 'DocumentReference', {'patient': patient_id, 'type': document_type})
            except (backend.EcwBackendError, httpx.HTTPError) as exc:
                cause = exc.__cause__
                if ((isinstance(exc, backend.EcwResourceUnavailable) and exc.http_status == 404)
                        or (isinstance(cause, httpx.HTTPStatusError)
                            and cause.response.status_code in {400, 404, 422})):
                    # Some eCW endpoints reject a typed filter while the
                    # patient-only DocumentReference view remains available.
                    return []
                if document_type == '64290-0':
                    raise
                # Optional patient-document access must not hide a returned insurance card.
                return []

        # Check primary card access first; a denial must stop optional searches.
        # The patient-document and patient-wide views can expose different files.
        primary_documents = await typed_documents('64290-0')
        optional_groups = await asyncio.gather(
            typed_documents('103140-0'),
            backend._search(client, issuer, token, 'DocumentReference', {'patient': patient_id}),
        )
        groups = [primary_documents, *optional_groups]
        rows = [row for group in groups for row in group]
        binaries = {row.get('id'): row for row in rows if row.get('resourceType') == 'Binary' and row.get('id')}
        unique_included = {}
        for group in groups:
            documents = [row for row in group if row.get('resourceType') == 'DocumentReference']
            images = [row for row in group if row.get('resourceType') == 'Binary']
            if len(documents) == len(images) == 1 and len(documents[0].get('content', [])) == 1:
                unique_included[documents[0].get('id')] = images[0]

        binary_token = None
        binary_token_lock = asyncio.Lock()

        async def attachment_bytes(row: dict, attachment: dict) -> bytes:
            nonlocal binary_token
            mime = attachment.get('contentType')
            data = attachment.get('data')
            if not data:
                url = urljoin(issuer + '/', str(attachment.get('url') or ''))
                # Never forward credentials to external attachment hosts or redirects.
                if not url.startswith(issuer + '/Binary/') or '?' in url or '#' in url or '/..' in url:
                    raise backend.EcwBackendError('This card attachment is not available through the authorized eCW connection.')
                resource = binaries.get(url.rsplit('/', 1)[-1])
                if resource is None:
                    included = unique_included.get(row.get('id')) or {}
                    if included.get('contentType') == mime:
                        resource = included
                if resource is None:
                    if binary_token is None:
                        async with binary_token_lock:
                            if binary_token is None:
                                binary_token = await backend._access_token(client, client_id, issuer, ('system/Binary.read',))
                    with backend._stage('resource_read', resource='binary') as facts:
                        response = await client.get(url, headers={'Authorization': 'Bearer ' + binary_token, 'Accept': 'application/fhir+json'})
                        facts['http_status'] = response.status_code
                        response.raise_for_status()
                        resource = response.json()
                if resource.get('resourceType') != 'Binary' or resource.get('contentType') != mime:
                    raise backend.EcwBackendError('The eCW card attachment has an unexpected format.')
                data = resource.get('data')
            if not isinstance(data, str) or len(data) > 14_000_000:
                raise backend.EcwBackendError('The card attachment exceeds the supported size.')
            try:
                return base64.b64decode(data, validate=True)
            except ValueError as exc:
                raise backend.EcwBackendError('The eCW card attachment could not be read.') from exc

        def card_text(text: str) -> bool:
            fields = golden._card_fields(text)
            return (all(fields.get(name) for name in golden.CARD_IDENTITY_PATTERNS)
                    and bool(fields.get('rx_bin') or fields.get('rx_pcn') or re.search(
                        r'\b(?:health\s+plan|health\s+insurance|copay|co-pay|ppo|hmo|urgent\s+care|emergency\s+room)\b',
                        text, re.I))
                    and bool(re.search(r'\b(?:insurance|member(?:\s+id)?)\s+cards?\b', text, re.I)
                             or fields.get('rx_bin') or fields.get('rx_pcn')))

        def card_images(page: fitz.Page, text: str) -> list[dict]:
            if not re.search(r'\bmember\s+id\s+cards?\b', text, re.I):
                return []
            fields = golden._card_fields(text)
            if not (fields.get('member_id') and fields.get('group_number')):
                return []
            images = []
            for item in page.get_image_info(xrefs=True):
                rect = fitz.Rect(item['bbox'])
                if (item['xref'] > 0 and item['width'] * item['height'] <= golden.MAX_PIXELS
                        and rect.height > 0
                        and .03 <= rect.get_area() / page.rect.get_area() <= .5
                        and 1.2 <= rect.width / rect.height <= 2.5):
                    images.append(item)
            return images[:2]

        def scanned_member_card(text: str) -> bool:
            if not golden._card_fields(text).get('member_name'):
                return False
            if not (re.search(r'(?im)\bparticipant[ \t]*id[ \t]*#?[ \t]*:[ \t]*[A-Z0-9-]{5,30}\b', text)
                    and re.search(r'(?im)\bgroup[ \t]*id[ \t]*no\.?[ \t]*:[ \t]*[A-Z0-9-]{3,30}\b', text)):
                return False
            return sum(bool(re.search(pattern, text, re.I)) for pattern in (
                r'\btype\s+of\s+coverage\b', r'\bmedical\s+network\b',
                r'\bpharmacy\s+plan\b', r'\brx\s*bin\b')) >= 2

        def verified_generic_cards(mime: str, content: bytes, hint: bool) -> list[tuple[int | None, bytes]] | None:
            try:
                visual = visual_card_pages(mime, content)
                if visual:
                    return visual
                if mime != 'application/pdf':
                    return [(None, content)] if card_text(golden._image_text(content, local_mode='6')) else []
                with fitz.open(stream=content, filetype='pdf') as document:
                    if document.needs_pass or document.page_count > 40:
                        return None
                    if compact_card_packet(document):
                        return [(None, content)]
                    scanned = scanned_card_pages(document, content, hint=hint)
                    if scanned is not None:
                        return scanned
                    if document.page_count <= golden.MAX_PDF_PAGES:
                        text = '\n'.join(page.get_text(sort=True) for page in document)
                        if card_text(text):
                            return [(None, content)]
                        for page in document:
                            images = [item for item in page.get_image_info(xrefs=True)
                                      if item['xref'] > 0 and fitz.Rect(item['bbox']).get_area()
                                      >= page.rect.get_area() * golden.MIN_OCR_IMAGE_COVERAGE]
                            if not images:
                                continue
                            image = max(images, key=lambda item: fitz.Rect(item['bbox']).get_area())
                            if image['width'] * image['height'] > golden.MAX_PIXELS:
                                return None
                            text += '\n' + golden._image_text(document.extract_image(image['xref'])['image'])
                            if card_text(text) or scanned_member_card(text):
                                return [(None, content)]
                        return []
                    cards = []
                    for number in range(document.page_count):
                        with fitz.open() as page_pdf:
                            page_pdf.insert_pdf(document, from_page=number, to_page=number)
                            page_bytes = page_pdf.tobytes()
                        page = document[number]
                        page_text = golden._pdf_text(page_bytes)
                        if card_text(page_text):
                            cards.append((number, page_bytes))
                            continue
                        images = card_images(page, page_text)
                        if images:
                            with fitz.open() as card_pdf:
                                for item in images:
                                    card_page = card_pdf.new_page(width=item['width'], height=item['height'])
                                    card_page.insert_image(card_page.rect,
                                                           stream=document.extract_image(item['xref'])['image'])
                                cards.append((number, card_pdf.tobytes()))
                    return cards
            except golden.OCRServiceError:
                return None
            except (golden.GoldenCaseError, fitz.FileDataError, fitz.EmptyFileError):
                return []

        cards = []
        seen = set()
        unreadable = False
        for row in rows:
            for index, content in enumerate(row.get('content', [])):
                attachment = content.get('attachment') or {}
                mime = attachment.get('contentType')
                if not card_content(row, content):
                    continue
                key = str(row.get('id')) + ':' + str(index)
                if key in seen:
                    continue
                seen.add(key)
                if document_id is None:
                    card = {'id': key, 'title': attachment.get('title') or 'eCW insurance card', 'content_type': mime}
                    if include_bytes:
                        try:
                            card.update(_content=await attachment_bytes(row, attachment), _document_date=row.get('date'))
                        except (backend.EcwBackendError, httpx.HTTPError):
                            unreadable = True
                            continue
                    cards.append(card)
                elif key == document_id:
                    return await attachment_bytes(row, attachment), mime

        if metadata_only:
            return cards

        # eCW can omit card wording and file cards under other document types.
        # Inspect every supported patient-bound attachment before exposing it.
        examined = set()
        generic = []
        for row in rows:
            codes = {item.get('code') for item in (row.get('type') or {}).get('coding', []) if isinstance(item, dict)}
            if (row.get('resourceType') != 'DocumentReference' or row.get('status') != 'current'
                    or _reference(row.get('subject')) != 'Patient/' + patient_id
                    or '53245-7' in codes):
                continue
            for index, content in enumerate(row.get('content', [])):
                attachment = content.get('attachment') or {}
                mime = attachment.get('contentType')
                key = str(row.get('id')) + ':' + str(index)
                if key in seen or key in examined or mime not in {'application/pdf', 'image/png', 'image/jpeg'}:
                    continue
                if document_id is not None and document_id != key and not document_id.startswith(key + ':'):
                    continue
                examined.add(key)
                generic.append((row, attachment, key, mime))

        hints = {key: insurance_document_hint(row, attachment) for row, attachment, key, _ in generic}
        generic.sort(key=lambda item: not hints[item[2]])
        read_limit = asyncio.Semaphore(3)

        async def read_generic(item):
            row, attachment, _, _ = item
            async with read_limit:
                try:
                    return await attachment_bytes(row, attachment)
                except (backend.EcwBackendError, httpx.HTTPError):
                    return None
        def inspect_generic(mime: str, data: bytes, size: str, hint: bool):
            with CARD_INSPECTION_LOCK, backend._stage('card_inspect', resource=size):
                return verified_generic_cards(mime, data, hint)

        deferred_long = []
        found_generic = False
        for offset in range(0, len(generic), 6):
            batch = generic[offset:offset + 6]
            downloaded = await asyncio.gather(*(read_generic(item) for item in batch))
            candidates = []
            for item, data in zip(batch, downloaded):
                _, _, key, mime = item
                if data is None:
                    unreadable = True
                else:
                    priority = generic_priority(mime, data, hint=hints[key])
                    if priority == 0:
                        deferred_long.append(item)
                    else:
                        candidates.append((priority, key, mime, data))
            for priority in (4, 3, 2, 1):
                ranked = [item for item in candidates if item[0] == priority]
                for start in range(len(ranked)):
                    selected = ranked[start:start + 1]
                    inspected = await asyncio.gather(*(
                        asyncio.to_thread(inspect_generic, mime, data, 'short', hints[key])
                        for _, key, mime, data in selected
                    ))
                    for (_, key, mime, _), matches in zip(selected, inspected):
                        if matches is None:
                            unreadable = True
                            continue
                        for page, card_bytes in matches:
                            card_id = key if page is None else f'{key}:{page}'
                            if document_id is not None and card_id != document_id:
                                continue
                            seen.add(card_id)
                            if document_id is not None:
                                return card_bytes, mime
                            source_row, attachment, _, _ = next(item for item in batch if item[2] == key)
                            card = {'id': card_id, 'title': attachment.get('title') or source_row.get('description') or 'eCW insurance card', 'content_type': mime}
                            if include_bytes:
                                card.update(_content=card_bytes, _document_date=source_row.get('date'))
                            cards.append(card)
                            found_generic = True
                if priority in (4, 3) and found_generic and document_id is None:
                    return cards
        if found_generic and document_id is None:
            return cards
        for offset in range(len(deferred_long)):
            batch = deferred_long[offset:offset + 1]
            downloaded = await asyncio.gather(*(read_generic(item) for item in batch))
            selected = [(row, key, mime, data) for (row, _, key, mime), data in zip(batch, downloaded) if data is not None]
            unreadable = unreadable or len(selected) != len(batch)
            inspected = await asyncio.gather(*(
                asyncio.to_thread(inspect_generic, mime, data, 'long', hints[key]) for _, key, mime, data in selected
            ))
            for (row, key, mime, _), matches in zip(selected, inspected):
                if matches is None:
                    unreadable = True
                    continue
                for page, card_bytes in matches:
                    card_id = key if page is None else f'{key}:{page}'
                    if document_id is not None and card_id != document_id:
                        continue
                    seen.add(card_id)
                    if document_id is not None:
                        return card_bytes, mime
                    card = {'id': card_id, 'title': 'eCW insurance card', 'content_type': mime}
                    if include_bytes:
                        card.update(_content=card_bytes, _document_date=row.get('date'))
                    cards.append(card)
                if matches and document_id is None:
                    return cards
        if document_id is not None:
            raise backend.EcwBackendError('No matching insurance card was returned for this patient.')
        if not cards and unreadable:
            raise backend.EcwBackendError('Some eCW patient documents could not be read; card discovery is incomplete.')
        return cards
