"""Synthetic staff issue history, ownership, visit context and update checks."""

import asyncio
from unittest.mock import patch

import httpx
from fastapi import FastAPI

from app.api.routers.staff_flow import staff_issues


ISSUE = "de9c5441-af72-489f-9814-aef74d06f8e3"
STAFF = {"id": "staff-one", "practice_id": "clinic-one", "role": "staff", "display_name": "Example Staff"}
REPORT = {"id": ISSUE, "practice_id": "clinic-one", "created_by": "staff-one", "status": "submitted",
          "subject": "Synthetic issue", "description": "Original detail", "reporter_name": "Example Staff",
          "reporter_login": "staff-one", "created_at": "2026-12-01T10:00:00Z",
          "submitted_at": "2026-12-01T10:01:00Z", "resolved_at": None,
          "patient_name": "Example Person", "account_number": "EXAMPLE", "visit_at": "2026-11-30T15:00:00Z"}


def app():
    instance = FastAPI()
    instance.include_router(staff_issues.router)
    return instance


def test_my_reports_and_updates_are_creator_scoped():
    async def staff(_request):
        return STAFF

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=staff), \
             patch.object(staff_issues._staff.staff_store, "get_session", return_value=STAFF), \
             patch.object(staff_issues.store, "list_mine", return_value=(1, [REPORT])) as listed, \
             patch.object(staff_issues.store, "detail", return_value=REPORT), \
             patch.object(staff_issues.store, "files_page", return_value=(0, [])), \
             patch.object(staff_issues.store, "updates", return_value=[{
                 "id": ISSUE, "body": "New detail", "created_at": "2026-12-02T10:00:00Z",
                 "author_name": "Example Staff"}]), \
             patch.object(staff_issues.store, "add_update", return_value={
                 "id": ISSUE, "body": "More detail", "created_at": "2026-12-02T11:00:00Z"}) as added:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                mine = await client.get("/api/staff/prebooking-issues/mine")
                assert mine.status_code == 200
                assert mine.json()["issues"][0]["patient_name"] == "Example Person"
                listed.assert_called_once_with("clinic-one", "staff-one", 1)
                detail = await client.get(f"/api/staff/prebooking-issues/{ISSUE}")
                assert detail.status_code == 200
                assert detail.json()["updates"][0]["body"] == "New detail"
                update = await client.post(f"/api/staff/prebooking-issues/{ISSUE}/updates", json={"body": "More detail"}, headers={"Origin": staff_issues._staff.PUBLIC_BASE_URL})
                assert update.status_code == 201
                added.assert_called_once_with(ISSUE, "clinic-one", "staff-one", "More detail",
                                              developer=False, file_ids=[], comment_id=None)
                with patch.object(staff_issues._staff.staff_store, "get_session", return_value={**STAFF, "id": "other"}):
                    assert (await client.get(f"/api/staff/prebooking-issues/{ISSUE}")).status_code == 404
                    assert (await client.patch(f"/api/staff/prebooking-issues/{ISSUE}/status", json={"status": "resolved"},
                                               headers={"Origin": staff_issues._staff.PUBLIC_BASE_URL})).status_code == 404
                    assert (await client.delete(f"/api/staff/prebooking-issues/{ISSUE}",
                                                headers={"Origin": staff_issues._staff.PUBLIC_BASE_URL})).status_code == 404
    asyncio.run(run())


def test_completed_visit_context_is_copied_from_owned_cache():
    async def staff(_request):
        return STAFF

    patient = {"identity_status": "confirmed", "given_name": "Example", "family_name": "Person",
               "ecw_account_number": "EXAMPLE", "ecw_visit_cache": [
                   {"appointment_id": "visit-one", "status": "finished", "start": "2026-11-30T15:00:00Z"},
                   {"appointment_id": "visit-two", "status": "booked", "start": "2026-12-20T15:00:00Z"}]}

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=staff), \
             patch.object(staff_issues._staff.staff_store, "get_patient", return_value=patient), \
             patch.object(staff_issues.store, "create", return_value={"id": ISSUE}) as create:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                body = {"subject": "Synthetic issue", "description": "Example detail",
                        "patient_id": "patient-one", "appointment_id": "visit-one"}
                assert (await client.post("/api/staff/prebooking-issues", json=body)).status_code == 201
                create.assert_called_once_with("clinic-one", "staff-one", "Synthetic issue", "Example detail",
                                               "Example Person", "EXAMPLE", "2026-11-30T15:00:00Z")
                body["appointment_id"] = "visit-two"
                assert (await client.post("/api/staff/prebooking-issues", json=body)).status_code == 422
                assert create.call_count == 1
    asyncio.run(run())


def test_profile_issue_context_requires_owned_confirmed_patient():
    async def staff(_request):
        return STAFF

    patient = {"identity_status": "confirmed", "given_name": "Example", "family_name": "Person",
               "ecw_account_number": "EXAMPLE"}

    async def run():
        with patch.object(staff_issues._staff, "require_staff", side_effect=staff), \
             patch.object(staff_issues._staff.staff_store, "get_patient", return_value=patient) as lookup, \
             patch.object(staff_issues.store, "create", return_value={"id": ISSUE}) as create:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app()), base_url="http://test") as client:
                body = {"subject": "Profile error", "description": "Synthetic visible error",
                        "patient_id": "patient-one"}
                assert (await client.post("/api/staff/prebooking-issues", json=body)).status_code == 201
                lookup.assert_called_once_with("patient-one", "clinic-one")
                create.assert_called_once_with("clinic-one", "staff-one", "Profile error", "Synthetic visible error",
                                               "Example Person", "EXAMPLE", None)
                lookup.return_value = None
                assert (await client.post("/api/staff/prebooking-issues", json=body)).status_code == 404
                lookup.return_value = {**patient, "identity_status": "unconfirmed"}
                assert (await client.post("/api/staff/prebooking-issues", json=body)).status_code == 404
                assert (await client.post("/api/staff/prebooking-issues", json={
                    "subject": "Visit error", "description": "Synthetic", "appointment_id": "visit-one"
                })).status_code == 422
                assert create.call_count == 1
    asyncio.run(run())
