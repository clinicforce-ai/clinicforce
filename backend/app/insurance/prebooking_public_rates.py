"""Patient-free Transparency in Coverage research for missing prospective rates.

The worker reads complete, provider-bound public files and retains references, not
member allowances. An inconclusive or incomplete file cannot authorize a charge.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import ipaddress
import json
import re
import socket
from contextlib import contextmanager
from datetime import date
from time import monotonic
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html

from app.insurance import commercial, prebooking_public_plans

SCHEMA_VERSION = 1
MAX_DOWNLOAD = 750_000_000
SCAN_SECONDS = 180


def public_plan_ids(product: dict) -> list[str]:
    plan_ids = {str(product.get(key) or "").strip() for key in ("plan_number", "group_number")}
    return sorted(value for value in plan_ids if re.fullmatch(r"(?:\d{9}|\d{5}[A-Z]{2}\d{7})", value, re.I))


def scope(payer: dict, product: dict, context: dict, day: str, lines: list[dict], network: str) -> dict | None:
    names = product.get("names") or []
    plan_ids = public_plan_ids(product)
    roots = prebooking_public_plans._publishers(payer["displayName"], payer)
    codes = sorted({line["code"] for line in lines if not line.get("modifiers")})
    if (len(names) != 1 or not plan_ids or not roots or not codes or not context.get("tin")
            or not context.get("rendering_npi") or not context.get("place_of_service")
            or network not in {"in_network", "out_of_network"}):
        return None
    return {"payer": payer["stediId"], "roots": roots, "product": commercial._key(names[0]),
            "plan_ids": plan_ids, "npi": context["rendering_npi"], "tin": str(context["tin"]).replace("-", ""),
            "pos": context["place_of_service"], "day": day, "codes": codes, "network": network, "version": SCHEMA_VERSION}


def fingerprint(query: dict) -> str:
    return hashlib.sha256(json.dumps(query, sort_keys=True).encode()).hexdigest()


def _public_url(url: str) -> bool:
    try:
        host = urlsplit(url).hostname or ""
        if not re.fullmatch(r"[a-z0-9.-]+\.[a-z]{2,}", host) or not prebooking_public_plans._allowed(url, (host,)):
            return False
        addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        return bool(addresses) and all(ipaddress.ip_address(item[4][0]).is_global for item in addresses)
    except (OSError, ValueError):
        return False


class _Stream(io.RawIOBase):
    def __init__(self, chunks, deadline: float):
        self.chunks, self.deadline = iter(chunks), deadline
        self.pending = b""
        self.downloaded = 0
        self.digest = hashlib.sha256()

    def readable(self):
        return True

    def readinto(self, target):
        if not self.pending:
            if monotonic() >= self.deadline:
                raise TimeoutError("Public price scan deadline")
            self.pending = next(self.chunks, b"")
            self.downloaded += len(self.pending)
            self.digest.update(self.pending)
            if self.downloaded > MAX_DOWNLOAD:
                raise ValueError("Public price file exceeds scan limit")
        count = min(len(target), len(self.pending))
        target[:count], self.pending = self.pending[:count], self.pending[count:]
        return count


@contextmanager
def _stream(url: str, deadline: float):
    if not _public_url(url):
        raise ValueError("Public price link outside public HTTPS scope")
    with httpx.Client(timeout=httpx.Timeout(15, connect=5), follow_redirects=False, trust_env=False) as client:
        with client.stream("GET", url) as response:
            response.raise_for_status()
            raw = _Stream(response.iter_raw(), deadline)
            with io.BufferedReader(raw) as stream:
                if stream.peek(2)[:2] == b"\x1f\x8b":
                    with gzip.GzipFile(fileobj=stream) as expanded:
                        yield expanded, raw
                else:
                    yield stream, raw


def _links(query: dict) -> list[str]:
    domains = tuple(domain for domain, _ in query["roots"])
    pages = [(root, domains, True) for _, root in query["roots"]]
    visited = set()
    found = []
    while pages and len(visited) < 8 and len(found) < 6:
        url, allowed, first_party = pages.pop(0)
        if url in visited:
            continue
        visited.add(url)
        try:
            page = html.fromstring(prebooking_public_plans._download(url, allowed))
        except (ValueError, OSError, httpx.HTTPError, html.etree.ParserError):
            continue
        for anchor in page.xpath("//a[@href]"):
            target = urljoin(url, anchor.get("href"))
            label = f"{anchor.text_content()} {target}".casefold()
            if not re.search(r"transparency|machine.readable|\bmrfs?\b|table.of.contents|index\.json", label):
                continue
            if re.search(r"\.json(?:\.gz)?$", target, re.I) and _public_url(target):
                found.append(target)
            elif prebooking_public_plans._allowed(target, allowed):
                pages.append((target, allowed, first_party))
            elif first_party and _public_url(target):
                # A direct official transparency link may name the payer's
                # contracted file publisher. Only follow that publisher's site.
                pages.append((target, (urlsplit(target).hostname,), False))
    return list(dict.fromkeys(found))[:6]


def _matching_files(stream, query: dict) -> set[str]:
    import ijson
    matched = set()
    for structure in ijson.items(stream, "reporting_structure.item"):
        plans = structure.get("reporting_plans") or []
        if any(commercial._key(plan.get("plan_name")) == query["product"]
               and str(plan.get("plan_id")) in query["plan_ids"] for plan in plans):
            if query.get("network") == "out_of_network":
                location = (structure.get("allowed_amount_file") or {}).get("location")
                if location:
                    matched.add(location)
            else:
                matched.update(row.get("location") for row in structure.get("in_network_files") or [] if row.get("location"))
    return matched


def _provider_group(group: dict, query: dict) -> bool:
    tin = group.get("tin") or {}
    return (str(tin.get("type") or "").lower() == "ein" and str(tin.get("value") or "").replace("-", "") == query["tin"]
            and query["npi"] in {str(npi) for npi in group.get("npi") or []})


def _matched_rates(stream, query: dict, provider_refs: set) -> dict[str, set[int]]:
    import ijson
    rates = {}
    for row in ijson.items(stream, "in_network.item"):
        code = row.get("billing_code")
        if (code not in query["codes"] or row.get("billing_code_type") not in {"CPT", "HCPCS"}
                or row.get("negotiation_arrangement") != "ffs"):
            continue
        for group in row.get("negotiated_rates") or []:
            if not (provider_refs.intersection(group.get("provider_references") or [])
                    or any(_provider_group(provider, query) for provider in group.get("provider_groups") or [])):
                continue
            for price in group.get("negotiated_prices") or []:
                if (price.get("negotiated_type") != "negotiated" or price.get("billing_class") != "professional"
                        or query["pos"] not in price.get("service_code", []) or price.get("billing_code_modifier")
                        or str(price.get("expiration_date") or "") < query["day"]):
                    continue
                cents = commercial._stedi_cents(price.get("negotiated_rate"))
                if cents is not None and cents > 0:
                    rates.setdefault(code, set()).add(cents)
    return rates


def _historical_oon_rates(stream, query: dict) -> dict[str, set[int]]:
    import ijson
    rates = {}
    for row in ijson.items(stream, "out_of_network.item"):
        code = row.get("billing_code")
        if code not in query["codes"] or row.get("billing_code_type") not in {"CPT", "HCPCS"}:
            continue
        for group in row.get("allowed_amounts") or []:
            tin = group.get("tin") or {}
            if (tin.get("type") != "ein" or str(tin.get("value") or "").replace("-", "") != query["tin"]
                    or query["pos"] not in group.get("service_code", [])):
                continue
            for payment in group.get("payments") or []:
                if payment.get("billing_code_modifier") or not any(query["npi"] in {str(npi) for npi in provider.get("npi") or []}
                        for provider in payment.get("providers") or []):
                    continue
                cents = commercial._stedi_cents(payment.get("allowed_amount"))
                if cents is not None and cents > 0:
                    rates.setdefault(code, set()).add(cents)
    return rates


def scan(query: dict) -> dict:
    """Complete a bounded public scan outside the interactive request."""
    import ijson
    deadline = monotonic() + SCAN_SECONDS
    files = set()
    try:
        for index in _links(query):
            with _stream(index, deadline) as (stream, _):
                files.update(_matching_files(stream, query))
        if not files:
            return {"status": "exact_public_plan_file_unavailable"}
        # A partial inventory cannot establish uniqueness of a published rate.
        if len(files) > 4:
            return {"status": "public_file_scope_too_broad"}
        candidates = {}
        provenance = []
        for url in sorted(files):
            if query.get("network") == "out_of_network":
                with _stream(url, deadline) as (stream, raw):
                    for code, amounts in _historical_oon_rates(stream, query).items():
                        candidates.setdefault(code, set()).update(amounts)
                    provenance.append({"url": url, "sha256": raw.digest.hexdigest(), "retrieved": date.today().isoformat()})
                continue
            providers = set()
            with _stream(url, deadline) as (stream, _):
                for row in ijson.items(stream, "provider_references.item"):
                    if any(_provider_group(group, query) for group in row.get("provider_groups") or []):
                        providers.add(row.get("provider_group_id"))
                    elif row.get("location"):
                        with _stream(row["location"], deadline) as (external, _):
                            if any(_provider_group(group, query) for group in ijson.items(external, "provider_groups.item")):
                                providers.add(row.get("provider_group_id"))
            with _stream(url, deadline) as (stream, raw):
                for code, amounts in _matched_rates(stream, query, providers).items():
                    candidates.setdefault(code, set()).update(amounts)
                provenance.append({"url": url, "sha256": raw.digest.hexdigest(), "retrieved": date.today().isoformat()})
        if query.get("network") == "out_of_network":
            return {"status": "historical_out_of_network_reference", "ranges": {code: [min(amounts), max(amounts)] for code, amounts in candidates.items()},
                    "sources": provenance, "current_allowance_verified": False}
        return {"status": "complete", "rates": {code: next(iter(amounts)) for code, amounts in candidates.items() if len(amounts) == 1},
                "conflicting_codes": sorted(code for code, amounts in candidates.items() if len(amounts) > 1), "sources": provenance}
    except (ValueError, OSError, httpx.HTTPError, ijson.JSONError):
        return {"status": "public_rate_source_incomplete"}



def cached_rates(payer_id: str, product: dict, source: dict, inputs: dict) -> dict:
    from psycopg import Error as DatabaseError
    from app.core import prebooking_public_rate_store
    names = product.get("names") or []
    ids = public_plan_ids(product)
    billing = source.get("billing_provider") or {}
    npi = (source.get("rendering_provider") or {}).get("npi")
    if len(names) != 1 or not ids or not billing.get("tin") or not npi:
        return {}
    try:
        records = prebooking_public_rate_store.matching(payer_id, commercial._key(names[0]), npi,
            str(billing["tin"]).replace("-", ""), inputs["place_of_service"], inputs["service_date"], ids)
    except (DatabaseError, RuntimeError):
        return {}
    by_code = {}
    conflicting = set()
    for row in records:
        result = row["result"]
        conflicting.update(result.get("conflicting_codes") or [])
        for code, cents in (result.get("rates") or {}).items():
            by_code.setdefault(code, {})[cents] = result.get("sources") or []
    return {code: {"cents": next(iter(rates)), "sources": next(iter(rates.values()))}
            for code, rates in by_code.items() if len(rates) == 1 and code not in conflicting}
