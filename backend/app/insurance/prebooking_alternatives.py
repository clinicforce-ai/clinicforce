"""Read a separately configured payer route when the Stedi route is unavailable."""

import os

from fastapi import HTTPException

from app.insurance import availity, availity_results, identity
from app.insurance.availity_response import unwrap


def availity_enabled(practice_id: str) -> bool:
    scope = os.getenv("STAFF_INTEGRATION_PRACTICE_IDS", "").strip() or os.getenv("STAFF_INTEGRATION_PRACTICE_ID", "")
    return (os.getenv("AVAILITY_ENVIRONMENT", "").strip().lower() == "production"
            and practice_id in {part.strip() for part in scope.split(",")})


async def availity_coverage(details: dict, provider: dict, payer: dict,
                            service_date: str, practice_id: str) -> dict | None:
    from app.api.routers.insurance_v2 import configuration

    if not availity_enabled(practice_id) or not all(
            details.get(key) for key in ("given_name", "family_name", "birth_date", "member_id")):
        return None
    try:
        settings, practice, _ = configuration()
    except (HTTPException, ValueError):
        return None
    if settings.environment != "production" or not (settings.client_id and settings.client_secret):
        return None
    npi = provider.get("npi")
    configured = (practice.get("providers") or {}).get(npi)
    submitter = practice.get("submitter_id")
    if not configured or not submitter:
        return None
    mappings = practice.get("stedi_payer_ids") or {}
    payer_ids = {candidate for candidate, stedi_id in mappings.items() if stedi_id == payer.get("stediId")}
    if len(payer_ids) != 1:
        return None
    payer_id = payer_ids.pop()
    body = {"payerId": payer_id, "providerNpi": npi, "providerLastName": configured.get("lastName"),
            "providerTaxId": configured.get("ein"), "submitterId": submitter,
            "memberId": details["member_id"], "patientFirstName": details["given_name"],
            "patientLastName": details["family_name"], "patientBirthDate": details["birth_date"],
            "subscriberRelationship": "18" if details.get("relationship") == "self" else "G8",
            "asOfDate": service_date, "serviceType": "30"}
    if details.get("relationship") == "dependent":
        return None  # The known gateway route requires an exact relationship code.
    gateway = availity.gateway(settings)
    reply = await gateway.request("POST", availity.PATHS["coverage"],
                                  data={key: value for key, value in body.items() if value}, resource="coverage")
    if reply.get("outcome") == "pending" and reply.get("resource_id"):
        reply = await gateway.request("GET", f'{availity.PATHS["coverage"]}/{reply["resource_id"]}',
                                      resource="coverage")
    if reply.get("outcome") != "complete" or reply.get("mock_response"):
        return None
    payload = reply.get("payload") or {}
    coverage = unwrap(payload, "coverage")
    patient = coverage.get("patient") or {}
    subscriber = coverage.get("subscriber") or {}
    payer_record = coverage.get("payer") or {}
    if (coverage.get("asOfDate") != service_date or payer_record.get("payerId") != payer_id
            or not isinstance(patient, dict) or not isinstance(subscriber, dict)
            or identity.normalized(patient.get("firstName")) != identity.normalized(details["given_name"])
            or identity.normalized(patient.get("lastName")) != identity.normalized(details["family_name"])
            or identity.birth_date(patient.get("birthDate")) != details["birth_date"]
            or identity.normalized(subscriber.get("memberId") or patient.get("memberId"))
                != identity.normalized(details["member_id"])):
        return None
    return availity_results.coverage(payload)
