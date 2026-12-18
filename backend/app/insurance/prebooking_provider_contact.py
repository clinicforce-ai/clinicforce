"""Discover a verified provider eligibility contact from public payer pages."""
from __future__ import annotations

import re
from urllib.parse import urljoin, urlsplit

import httpx
from lxml import html

from app.insurance import prebooking_public_plans as public

_PHONE = re.compile(r'(?<!\d)(?:1[-. ]?)?\(?[2-9]\d{2}\)?[-. ]\d{3}[-. ]\d{4}(?!\d)')


def _provider_numbers(page, *, medicare, plan_type):
    numbers = set()
    for element in page.xpath('//p|//li|//td'):
        text = ' '.join(element.text_content().split())
        lower = text.casefold()
        if (len(text) > 600 or not re.search(r'eligibility|benefits|provider (?:services|customer service)', lower)
                or re.search(r'\bfax\b|pharmacy|dental|vision|authorization|fraud|sales|tty', lower)):
            continue
        if re.search(r'\bmedicare\b', lower) and not medicare:
            continue
        if re.search(r'\bcommercial\b|employer[- ]sponsored', lower) and medicare:
            continue
        types = set(re.findall(r'\b(?:hmo|ppo|epo|pos)\b', lower))
        if types and str(plan_type or '').casefold() not in types:
            continue
        # A generic member-service number is not a provider verification route.
        if 'member services' in lower and 'provider' not in lower:
            continue
        matches = _PHONE.findall(text)
        if len(matches) == 1:
            numbers.add(re.sub(r'\D', '', matches[0])[-10:])
    return numbers


def discover(payer, plan_type, medicare):
    """No patient, member, group or private document content is sent publicly."""
    name = payer.get('displayName') or ''
    if medicare and 'humana' in name.casefold() and 'medicaid' not in name.casefold():
        # Official Humana medical Medicare provider eligibility and benefits line.
        return {'phone': '800-457-4708', 'source': 'https://provider.humana.com/help-and-support'}
    candidates = {}
    for domain, root in public._publishers(name, payer):
        try:
            page = html.fromstring(public._download(root, (domain,)))
            links = []
            for link in page.xpath('//a[@href]'):
                url = urljoin(root, link.get('href'))
                label = ' '.join([urlsplit(url).path, link.text_content()]).casefold()
                if public._allowed(url, (domain,)) and 'provider' in label and re.search(r'contact|help|support|service', label):
                    links.append(url)
            for url in list(dict.fromkeys(links))[:3]:
                contact = html.fromstring(public._download(url, (domain,)))
                for phone in _provider_numbers(contact, medicare=medicare, plan_type=plan_type):
                    candidates[phone] = url
        except (ValueError, OSError, httpx.HTTPError, html.etree.ParserError):
            continue
    if len(candidates) == 1:
        phone, url = next(iter(candidates.items()))
        return {'phone': phone, 'source': url}
    return {}
