"""Record Medicare scheduling checks against the originating staff estimate."""
from datetime import date

from fastapi import HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from app.api.routers import staff
from app.api.schemas.prebooking_medicare import PrebookingInsuranceConfirmation, PrebookingInsuranceConfirmed
from app.core import prebooking_recovery_store


def _validate_confirmation(value: PrebookingInsuranceConfirmation, result: dict) -> None:
    scheduling = result.get("medicare_scheduling") or {}
    ma = scheduling.get("medicare_advantage")
    if scheduling.get("status") == "do_not_schedule" or (ma or {}).get("network_status") == "out_of_network":
        raise HTTPException(422, "This private Medicare plan is out of network. Do not schedule.")
    if (scheduling.get("confirmation_token") != str(value.confirmation_token)
            or (result.get("coverage") or {}).get("status") != "active_today"):
        raise HTTPException(422, "Verify active coverage for the exact plan before confirming insurance.")
    if ma and (not ma.get("can_confirm") or not value.verified_in_network):
        raise HTTPException(422, "Confirm this provider is in network for the patient's exact Medicare Advantage plan.")
    if secondary := scheduling.get("medicare_secondary"):
        if secondary.get("primary_network_status") == "out_of_network":
            raise HTTPException(422, "The checked primary plan is out of network. Resolve participation before confirming insurance.")
        if not value.msp_reason or not value.verified_coordination:
            raise HTTPException(422, "Record the Medicare secondary reason and verify current coordination.")
        if value.msp_reason == "working" and not (value.verified_primary_card and value.verified_primary_network):
            raise HTTPException(422, "Verify the primary insurance card and the provider's network participation.")
        if value.msp_reason == "retired" and (not value.retirement_date or value.retirement_date > date.today()):
            raise HTTPException(422, "Enter a valid retirement date and verify the payer's coordination record.")
        if value.msp_reason == "other_or_unknown" and not value.msp_other_reason:
            raise HTTPException(422, "Record the other or unknown Medicare secondary reason.")


@staff.router.post("/prebooking-estimate/confirm-insurance", response_model=PrebookingInsuranceConfirmed,
                   description="Record staff Medicare Advantage network and Medicare Secondary Payer verification on the completed, clinic- and staff-owned estimate. Confirming does not change payer order, price, coverage evidence or create an appointment. An out-of-network Medicare Advantage result is a server-enforced hard stop.")
async def prebooking_confirm_insurance(value: PrebookingInsuranceConfirmation, request: Request):
    actor = await staff.require_staff(request)
    scope = (str(value.confirmation_token), actor["id"], actor["practice_id"])
    job = await run_in_threadpool(prebooking_recovery_store.read, scope[0], scope[1], False, scope[2])
    if not job or job.get("state") != "complete":
        raise HTTPException(404, "This estimate is unavailable or expired. Check insurance again.")
    result = job.get("result") or {}
    _validate_confirmation(value, result)
    if (result.get("medicare_scheduling") or {}).get("status") != "verified":
        if not await run_in_threadpool(prebooking_recovery_store.confirm_insurance, *scope,
                                       value.model_dump(mode="json", exclude={"confirmation_token"})):
            raise HTTPException(409, "This estimate changed. Reopen the completed insurance check.")
    return JSONResponse({"status": "verified"}, headers=staff.NO_STORE)
