"""PRISMANet IAS boundary. A contracted transport supplies discovery and retrieval."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Protocol

from app.core import patient_ias, patient_ias_imports


class PrismanetUnavailable(Exception):
    """No approved production participant transport is configured."""


@dataclass(frozen=True)
class DiscoveredPatient:
    source_hcid: str
    patient_ref: str
    demographics: dict[str, str]


class PrismanetClient(Protocol):
    async def discover(
        self, claims_token: str, verified_claims: dict[str, Any],
        self_asserted: dict[str, str], consent_version: str,
    ) -> list[DiscoveredPatient]: ...

    async def retrieve(self, claims_token: str, patient: DiscoveredPatient) -> dict[str, Any]: ...

    async def report_mismatch(self, patient: DiscoveredPatient) -> None: ...


def configured() -> bool:
    # shortcut: PRISMANet has not supplied ClinicForce's participant API contract;
    # enable only after a production transport implements PrismanetClient.
    return False


def _text(value: Any) -> str:
    return value.strip().casefold() if isinstance(value, str) else ""


def verified_demographics(claims: dict[str, Any]) -> dict[str, str]:
    address = claims.get("address")
    if not isinstance(address, dict):
        raise ValueError("Verified address is missing")
    fields = {
        "given_name": claims.get("given_name"),
        "family_name": claims.get("family_name"),
        "birthdate": claims.get("birthdate"),
        "street_address": address.get("street_address"),
        "locality": address.get("locality"),
        "regionality": address.get("regionality"),
        "postal_code": address.get("postal_code"),
        "email": claims.get("email"),
        "phone_number": claims.get("phone_number"),
    }
    required = ("given_name", "family_name", "birthdate", "street_address", "locality", "regionality", "postal_code")
    if any(not _text(fields[key]) for key in required) or not (_text(fields["email"]) or _text(fields["phone_number"])):
        raise ValueError("Required verified demographics are missing")
    return {key: value.strip() for key, value in fields.items() if isinstance(value, str) and value.strip()}


def _matches(expected: dict[str, str], returned: dict[str, str], self_asserted: dict[str, str]) -> bool:
    if any(_text(expected[key]) != _text(returned.get(key)) for key in ("given_name", "family_name", "birthdate")):
        return False
    if any(
        _text(self_asserted[key]) != _text(returned.get(key))
        for key in ("given_name", "family_name", "birthdate")
        if _text(self_asserted.get(key))
    ):
        return False
    return any(
        _text(expected.get(key)) and _text(expected.get(key)) == _text(returned.get(key))
        for key in ("street_address", "email", "phone_number")
    )


def _valid_fhir_bundle(bundle: dict[str, Any], expected: dict[str, str], candidate: DiscoveredPatient) -> bool:
    if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle" or not isinstance(bundle.get("entry"), list) or len(bundle["entry"]) > 1000:
        return False
    patients = [
        entry.get("resource") for entry in bundle["entry"]
        if isinstance(entry, dict) and isinstance(entry.get("resource"), dict)
        and entry["resource"].get("resourceType") == "Patient"
    ]
    if len(patients) != 1:
        return False
    patient = patients[0]
    remote_id = patient.get("id")
    if not isinstance(remote_id, str) or not remote_id or candidate.patient_ref.rsplit("/", 1)[-1] != remote_id:
        return False
    names = patient.get("name")
    if not isinstance(names, list) or not names or not isinstance(names[0], dict):
        return False
    given = names[0].get("given")
    returned = {
        "given_name": given[0] if isinstance(given, list) and given else "",
        "family_name": names[0].get("family", ""),
        "birthdate": patient.get("birthDate", ""),
    }
    if not all(_text(expected[key]) == _text(returned[key]) for key in returned):
        return False
    for entry in bundle["entry"]:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if not isinstance(resource, dict):
            return False
        for field in ("subject", "patient", "beneficiary"):
            reference = resource.get(field)
            if isinstance(reference, dict) and reference.get("reference") not in {f"Patient/{remote_id}", candidate.patient_ref}:
                return False
    return True


async def query(
    patient_id: str, claims_token: str, claims: dict[str, Any],
    self_asserted: dict[str, str], client: PrismanetClient | None = None,
) -> int:
    """Discover, double-check, retrieve and save only matching FHIR responders."""
    if client is None:
        raise PrismanetUnavailable("PRISMANet participant transport is unavailable")
    if not await asyncio.to_thread(patient_ias.has_active_consent, patient_id):
        raise PrismanetUnavailable("IAS consent is unavailable")
    verified = verified_demographics(claims)
    await asyncio.to_thread(patient_ias.record_event, patient_id, "query_started")
    try:
        candidates = await client.discover(claims_token, claims, self_asserted, patient_ias.NOTICE_VERSION)
        if len(candidates) > 100:
            raise ValueError("Too many discovery candidates")
        imported = 0
        for candidate in candidates:
            if not isinstance(candidate.source_hcid, str) or not candidate.source_hcid.startswith("urn:oid:") or not isinstance(candidate.patient_ref, str) or not candidate.patient_ref or not _matches(verified, candidate.demographics, self_asserted):
                await client.report_mismatch(candidate)
                await asyncio.to_thread(patient_ias_imports.purge, patient_id, candidate.source_hcid)
                await asyncio.to_thread(patient_ias.record_event, patient_id, "mismatch")
                continue
            if not await asyncio.to_thread(patient_ias.has_active_consent, patient_id):
                raise PrismanetUnavailable("IAS consent was revoked")
            bundle = await client.retrieve(claims_token, candidate)
            if not _valid_fhir_bundle(bundle, verified, candidate):
                await client.report_mismatch(candidate)
                await asyncio.to_thread(patient_ias_imports.purge, patient_id, candidate.source_hcid)
                await asyncio.to_thread(patient_ias.record_event, patient_id, "mismatch")
                continue
            if not await asyncio.to_thread(patient_ias.has_active_consent, patient_id):
                raise PrismanetUnavailable("IAS consent was revoked")
            await asyncio.to_thread(patient_ias_imports.save, patient_id, candidate.source_hcid, bundle)
            imported += 1
        await asyncio.to_thread(patient_ias.record_event, patient_id, "query_completed")
        return imported
    except Exception:
        await asyncio.to_thread(patient_ias.record_event, patient_id, "query_failed")
        raise
