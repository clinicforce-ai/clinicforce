"""Free plan research on a verified alternate route. No member data leaves the service."""
from __future__ import annotations

import re
from urllib.parse import urljoin

import httpx
from lxml import html

from app.insurance import commercial, prebooking_public_plans as public, stedi_payers
from app.insurance.prebooking_document_rules import _bound


def home_scope(evidence: dict) -> dict | None:
    """Use the verified issuer from the linked 271, never a guessed name or card prefix."""
    product = commercial.plan_details(evidence)
    verifier = product.get("verification_payer") or {}
    name = verifier.get("name")
    if not name or not verifier.get("payer_id") or not product.get("group_number"):
        return None
    for check in (evidence.get("_prebooking_home_checks") or {}).values():
        if (check.get("status") in {"member_terms_unavailable", "procedure_bound"}
                and check.get("home_payer") and check.get("plan")
                and stedi_payers._same_name(name, check["plan"], [])):
            return {"name": check["plan"], "route": check["home_payer"]}
    return None


def _links(root: str, domain: str, product: dict) -> tuple[list[str], bool]:
    """Look for product-labelled material. Public templates are research leads only."""
    page = html.fromstring(public._download(root, (domain,)))
    text = " ".join(page.text_content().split())
    generic = bool(re.search(r"general reference only|not official plan documents", text, re.I))
    names = [commercial._key(x) for x in product.get("names") or []]
    identifiers = [str(product.get(k) or "") for k in ("group_number", "plan_number")]
    links = []
    for anchor in page.xpath("//a[@href]"):
        url = urljoin(root, anchor.get("href"))
        if not public._allowed(url, (domain,)) or not url.lower().endswith(".pdf"):
            continue
        title = " ".join(anchor.text_content().split())
        if any(name and name in commercial._key(title) for name in names) or any(
                len(key) >= 4 and re.search(rf"(?<!\w){re.escape(key)}(?!\w)", title, re.I)
                for key in identifiers):
            links.append(url)
    return list(dict.fromkeys(links)), generic


def research(evidence: dict, day: str, codes: list[str]) -> tuple[dict, dict]:
    """Check the home plan's public catalogue; bind only exact dated plan documents."""
    scope = home_scope(evidence)
    if not scope:
        return {"status": "home_plan_unavailable"}, {}
    name = scope["name"]
    publisher = public._publisher(name)
    summary = {"home_plan": name, "status": "home_publisher_unavailable", "codes": codes}
    if not publisher:
        return summary, {}
    domain, root = publisher
    summary["catalogue"] = root
    product = commercial.plan_details(evidence)
    try:
        links, generic = _links(root, domain, product)
    except (httpx.HTTPError, ValueError, OSError, html.etree.ParserError):
        return {**summary, "status": "home_catalogue_unavailable"}, {}
    summary.update(status="home_plan_document_unmatched", public_templates_only=generic,
                   candidate_count=len(links), checked=0)
    if generic:
        summary["status"] = "member_plan_document_required"
        return summary, {}
    if len(links) > 4:
        return {**summary, "status": "multiple_home_plan_variants"}, {}
    results = {}
    for i, url in enumerate(links):
        document = public.read_document(name, {"url": url}, "deductible", "diagnostic")
        summary["checked"] += 1
        if document.get("status") != "read" or document.get("ocr_pages_pending"):
            return {**summary, "status": "home_plan_review_incomplete"}, {}
        if _bound(document, product, None, day, evidence):
            results[f"home:{i}"] = document
    if results:
        summary["status"] = "home_plan_documents_matched"
    return summary, results
