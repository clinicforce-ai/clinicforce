"""Visually identify patient-bound eCW card scans without assuming card dimensions."""

import json
import os
import re

import boto3
import fitz
from botocore.config import Config

from app.ingestion.bedrock_extractor import BEDROCK_MODEL_ID


_SYSTEM = (
    'Inspect the supplied PDF visually. Reply with JSON only: {"card_pages": [1-based page numbers]}. '
    'Include a page only if it visibly contains an actual patient health insurance member ID card, '
    'whether the card fills a letter-size scanned page or appears within it. '
    'Exclude insurance forms, claims, eligibility responses, EOBs, and clinical notes. '
    'Do not transcribe names, numbers, or any other document contents.'
)
_PAGE_SYSTEM = (
    'Look at the supplied page. Return one JSON object: '
    '{"insurance_id_card": true or false, "page_kind": "card|insurance_form|clinical|other"}. '
    'A card can be printed or scanned on a full letter-size page, and may be front/back. '
    'It must show a health insurer/member ID card, not merely a claim, eligibility form, '
    'EOB, enrollment document, or insurance information form. '
    'Do not transcribe any document contents.'
)


def _answer(client, system: str, content: list[dict]) -> dict:
    response = client.converse(
        modelId=BEDROCK_MODEL_ID, system=[{'text': system}],
        messages=[{'role': 'user', 'content': content}],
        inferenceConfig={'maxTokens': 100, 'temperature': 0},
    )
    output = ''.join(block.get('text', '') for block in response['output']['message']['content'])
    match = re.search(r'\{[^{}]*\}', output)
    return json.loads(match.group()) if match else {}


def _page_image(page: fitz.Page) -> bytes | None:
    scale = min(1.4, 1600 / max(page.rect.width, page.rect.height))
    png = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False).tobytes('png')
    return png if len(png) <= 3_500_000 else None


def visual_card_pages(mime: str, content: bytes) -> list[tuple[int | None, bytes]] | None:
    """Return independently confirmed card pages, or None when vision is unavailable."""
    if not (os.getenv('ECS_CONTAINER_METADATA_URI_V4') or os.getenv('INSURANCE_CARD_VISION') == 'bedrock'):
        return None
    if mime not in {'application/pdf', 'image/png', 'image/jpeg'}:
        return None
    try:
        client = boto3.client('bedrock-runtime', config=Config(connect_timeout=3, read_timeout=45,
            retries={'max_attempts': 1}))
        if mime != 'application/pdf':
            with fitz.open(stream=content, filetype='png' if mime == 'image/png' else 'jpeg') as image:
                png = _page_image(image[0])
            if png is None:
                return None
            result = _answer(client, _PAGE_SYSTEM, [
                {'text': 'Classify this image only; JSON only.'},
                {'image': {'format': 'png', 'source': {'bytes': png}}},
            ])
            return [(None, content)] if result.get('insurance_id_card') is True and result.get('page_kind') == 'card' else []
        if len(content) > 4_500_000:
            return None
        with fitz.open(stream=content, filetype='pdf') as document:
            if document.needs_pass or not 1 <= document.page_count <= 40:
                return None
            result = _answer(client, _SYSTEM, [
                {'text': 'Return only the card page numbers as JSON.'},
                {'document': {'format': 'pdf', 'name': 'patient-document', 'source': {'bytes': content}}},
            ])
            numbers = result.get('card_pages')
            if not isinstance(numbers, list) or any(type(n) is not int or not 1 <= n <= document.page_count for n in numbers):
                return None
            cards = []
            for number in sorted(set(numbers))[:4]:
                png = _page_image(document[number - 1])
                if png is None:
                    continue
                confirmed = _answer(client, _PAGE_SYSTEM, [
                    {'text': 'Classify this page only; JSON only.'},
                    {'image': {'format': 'png', 'source': {'bytes': png}}},
                ])
                if confirmed.get('insurance_id_card') is not True or confirmed.get('page_kind') != 'card':
                    continue
                if document.page_count == 1:
                    cards.append((None, content))
                else:
                    with fitz.open() as page_pdf:
                        page_pdf.insert_pdf(document, from_page=number - 1, to_page=number - 1)
                        cards.append((number - 1, page_pdf.tobytes()))
            return cards
    except Exception:
        # A vision failure must leave the existing OCR and typed-card path usable.
        return None
