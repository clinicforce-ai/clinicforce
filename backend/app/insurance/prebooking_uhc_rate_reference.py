"""Read the clinic's UHC Medicare Advantage appendix as a planning reference."""
from __future__ import annotations

from datetime import date, datetime
import hashlib
import re

from app.core import object_store, staff_store
from app.insurance import commercial, insurance_product, network_participation, payer_fees
from app.insurance.pricing.library_cash_tables import dollars


_APPENDIX = re.compile(r'^\s*Payment Appendix\s*[-–—]\s*Medicare Advantage\s*$', re.I | re.M)
_REFERENCE = re.compile(r'Fee Information Document:\s*(all except as listed below:\s*)?Effective Date\s+(\d{1,2}/\d{1,2}/\d{4}):\s*([A-Z]+\s+\w+)(?:\s*:\s*Provider Type:\s*Provider\s+Non-\s*Physician Provider)?', re.I)
_SAMPLE = re.compile(r'Representative Fee Schedule Sample\s*:\s*as of\s*(\d{1,2}/\d{1,2}/\d{4})', re.I)
_SCHEDULE = re.compile(r'^\s*Fee Schedule ID:\s*([A-Z]+\s+\w+)\s*-\s*NonFacility\s*$', re.I | re.M)
_HEADERS = ['cpthcpcs', 'modifier', 'cpthcpcsdescription', 'typeofservicedescription', 'placeofservice', 'feeamount']


def rendering_provider(context: dict, provider: dict) -> dict:
    """Retain this request's verified provider and bounded reference cache."""
    return {"npi": context.get("rendering_npi"), "roles": provider.get("roles") or [],
            "specialty_evidence": provider.get("specialty_evidence") or {},
            "_uhc_reference_cache": provider.setdefault("_uhc_reference_cache", {})}


def _provider_kind(source: dict, inputs: dict) -> str | None:
    provider = source.get('rendering_provider') or {}
    npi = provider.get('npi')
    evidence = provider.get('specialty_evidence') or {}
    if (not npi or npi != (inputs.get('rendering_provider') or {}).get('npi')
            or npi != evidence.get('npi') or evidence.get('source') != 'NPPES primary taxonomy'):
        return None
    taxonomy = str(evidence.get('taxonomy_code') or '').upper()
    if re.fullmatch(r'20[78][A-Z0-9]{6}X', taxonomy):
        return 'physician'
    if re.fullmatch(r'363[AL][A-Z0-9]{5}X', taxonomy):
        return 'nonphysician'
    return None


def _appendix_schedule(pages: dict[int, str], day: date, kind: str) -> tuple[str, date, int] | None:
    matches = []
    for number, text in pages.items():
        if not _APPENDIX.search(text) or 'Fee Information Document' not in text:
            continue
        for match in _REFERENCE.finditer(text):
            if ((kind == 'physician' and match[1]) or
                    (kind == 'nonphysician' and not match[1] and re.search(r'Non-\s*Physician Provider', match[0], re.I))):
                effective = datetime.strptime(match[2], '%m/%d/%Y').date()
                if effective <= day:
                    matches.append((' '.join(match[3].upper().split()), effective, number))
    return matches[0] if len(matches) == 1 else None


def _exclusion(pages: dict[int, str], label: str) -> str:
    available = ' '.join(' '.join(pages.values()).split())
    section = re.search(r'Section 2\.\s+Notwithstanding.{0,450}?Agreement will not apply to the Benefit Plan types described in the following line items:(.*?)Section 3\.\s+Definitions', available, re.I)
    if section:
        for marker, name in ((r'\blppo\b', 'Local PPO'), (r'\brppo\b', 'Regional PPO')):
            if (re.search(marker, label, re.I) and not re.search(r'\bgroup\b', label, re.I)
                    and re.search(r'\b' + name + r' Medicare Advantage Benefit Plans\b', section[1], re.I)):
                return f'{name} is excluded by the stored participation appendix. A separate agreement or rate remains unverified.'
    return 'Current product-specific contracted allowance is unverified.'


def _sample_rows(extracted: dict, day: date, schedule: str, codes: set[str]) -> dict[str, tuple[int, int]]:
    pages = {p['number']: p['text'] for p in extracted.get('pages') or []}
    matches: dict[str, set[tuple[int, int]]] = {}
    for table in extracted.get('tables') or []:
        locator = re.fullmatch(r'Page (\d+)', str(table.get('locator') or ''))
        rows = table.get('rows') or []
        if not locator or not rows or [commercial._key(cell) for cell in rows[0]] != _HEADERS:
            continue
        number = int(locator[1]); text = pages.get(number, '')
        sample, scope = _SAMPLE.search(text), _SCHEDULE.search(text)
        if not sample or not scope or ' '.join(scope[1].upper().split()) != schedule:
            continue
        as_of = datetime.strptime(sample[1], '%m/%d/%Y').date()
        if as_of.year != day.year or as_of > day:
            continue
        for row in rows[1:]:
            if len(row) != len(_HEADERS) or row[0] not in codes or row[1] != '00' or row[4].casefold() != 'nonfacility':
                continue
            if not re.fullmatch(r'\$\s*[\d,]+\.\d{2}', row[5]):
                continue
            amount = dollars(row[5])
            if amount > 0:
                matches.setdefault(row[0], set()).add((amount, number))
    return {code: next(iter(values)) for code, values in matches.items() if len(values) == 1}


def references(practice: str, payer_name: str, day: str, pos: str | None, source: dict,
               inputs: dict, product: dict, selected: list[dict]) -> dict[str, dict]:
    """Select a dated, checksum-bound sample for the verified provider class and CPT.

    A sample is still a benchmark even when the patient product is excluded
    from the underlying contract. It never authorizes a member charge.
    """
    names = product.get('names') or source.get('payer_plan_names') or []
    if (pos != '11' or payer_fees.payer_key(payer_name) != 'uhc' or not source.get('payer_plan_bound')
            or len(names) != 1 or not insurance_product.classify(names).startswith('medicare_advantage_')
            or len(source.get('payer_plan_names') or []) != 1
            or commercial._key(names[0]) != commercial._key(source['payer_plan_names'][0])):
        return {}
    kind = _provider_kind(source, inputs)
    if not kind:
        return {}
    date_value = date.fromisoformat(day)
    documents = {row['sha256']: row for row in staff_store.list_library(practice)
                 if row.get('sha256') and network_participation.nmct_library_contract([row], payer_name, day)}
    if len(documents) != 1:
        return {}
    document = next(iter(documents.values()))
    codes = {line['code'] for line in selected if not line.get('modifiers')}
    if not codes:
        return {}
    cache = (source.get("rendering_provider") or {}).get("_uhc_reference_cache")
    cache_key = repr((practice, document["id"], document["sha256"], day, kind, names[0], tuple(sorted(codes))))
    if cache is not None and cache_key in cache:
        return cache[cache_key]
    metadata = staff_store.get_library(document['id'], practice) or {}
    extracted = metadata.get('extraction') or {}
    digest = document['sha256']
    if (metadata.get('sha256') != digest or extracted.get('sha256') != digest
            or hashlib.sha256(object_store.get_object_bytes(metadata['object_key'])).hexdigest() != digest):
        return {}
    pages = {p['number']: p['text'] for p in extracted.get('pages') or []}
    chosen = _appendix_schedule(pages, date_value, kind)
    if not chosen:
        return {}
    schedule, effective, appendix_page = chosen
    samples = _sample_rows(extracted, date_value, schedule, codes)
    reason = _exclusion(pages, names[0])
    results = {code: {'allowed_cents': amount, 'source_sha256': digest, 'scope_issue': reason,
                   'source_reference': f'{document["label"]}, MA Payment Appendix page {appendix_page}, '
                                       f'{kind} {schedule} effective {effective}, sample page {page}. '
                                       'Planning reference only.'}
            for code, (amount, page) in samples.items()}
    if cache is not None and len(cache) < 16:
        cache[cache_key] = results
    return results
