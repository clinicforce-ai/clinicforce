"""Clinic date and provider choices for unsaved prebooking checks."""

from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException

from app.insurance import commercial_store


def today() -> str:
    try:
        return datetime.now(ZoneInfo(os.getenv("COMMERCIAL_PRACTICE_TIMEZONE", "America/New_York"))).date().isoformat()
    except ZoneInfoNotFoundError:
        raise HTTPException(503, "The clinic timezone is not configured correctly.") from None


def contexts(practice_id: str) -> list[dict]:
    """Offer clinic provider/location choices without claiming a payer network tier."""
    seen = set()
    choices = []
    for row in commercial_store.list_networks(practice_id):
        if row.get("status") != "verified":
            continue
        key = (row.get("billing_npi"), row.get("rendering_npi"),
               row.get("location_id"), row.get("place_of_service"))
        if key in seen:
            continue
        seen.add(key)
        choices.append({"id": row["id"], "label": f"{row.get('organization_name') or 'Clinic'} · "
                        f"location {row['location_id']} · provider {row['rendering_npi']} · POS {row['place_of_service']}"})
    return choices
