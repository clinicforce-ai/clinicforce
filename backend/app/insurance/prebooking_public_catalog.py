"""Bounded consensus extraction across a publisher catalogue’s same-name SBC variants."""

import hashlib
import re

import httpx

def read_catalog_document(document: dict) -> dict:
    """Retrieve every same-name SBC and expose only unanimous scoped exclusions."""
    from concurrent.futures import ThreadPoolExecutor
    from app.insurance.prebooking_public_programs import OSCAR_CDN, catalog_pdf_url
    from app.insurance.prebooking_public_plans import _download, _pdf_pages

    scope = document.get("official_catalog") or {}
    urls = document.get("variant_urls") or []
    if (not 1 <= len(urls) <= 4 or len(set(urls)) != len(urls)
            or any(not catalog_pdf_url(url, scope) for url in urls)):
        return {"status": "publisher_scope_mismatch"}

    def read_variant(url, content):
        pages = _pdf_pages(content, include_tables=True)
        rows = {}
        for number, page in enumerate(pages, 1):
            for row in re.findall(r"^\[Benefit row\] (.+ Not Covered)$", page or "", re.M):
                rows[row.casefold()] = {"text": row, "page": number}
        return {"url": url, "sha256": hashlib.sha256(content).hexdigest(),
                "first_page": pages[0] if pages else "", "rows": rows}

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            contents = list(executor.map(lambda url: _download(url, (OSCAR_CDN,)), urls))
        variants = [read_variant(url, content) for url, content in zip(urls, contents)]
    except (ValueError, OSError, RuntimeError, httpx.HTTPError):
        return {"status": "document_unavailable"}
    if not all(item["first_page"] for item in variants):
        return {"status": "document_no_extractable_text"}
    unanimous = set.intersection(*(set(item["rows"]) for item in variants))
    passages = [{**variants[0]["rows"][key],
                 "variant_pages": {item["url"]: item["rows"][key]["page"] for item in variants}}
                for key in sorted(unanimous)]
    digest = hashlib.sha256("".join(item["sha256"] for item in variants).encode()).hexdigest()
    return {**document, "status": "read", "sha256": digest, "cover": variants[0]["first_page"],
            "first_page": variants[0]["first_page"], "identified_product": document["label"],
            "variants": [{key: value for key, value in item.items() if key != "rows"} for item in variants],
            "passages": passages, "catalog_complete": True}
