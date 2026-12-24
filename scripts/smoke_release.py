#!/usr/bin/env python3
"""Check public release routes and the synthetic staging staff session flow."""
import argparse
import http.cookiejar
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from smoke_issue_report import exercise as exercise_issue_report


def exercise_prebooking(request):
    result = json.loads(request("/api/staff/prebooking-estimate/check", "POST", {
        "birth_date": "1980-01-01", "member_id": "SYNTHETIC-RELEASE",
        "payer_id": "84980", "insurer_text": "Blue Cross and Blue Shield of Texas",
        "reason": "EMG", "visit_type": "new", "planning_source": "clinic_scenario",
        "selected_services": [{"code": "95907", "units": 1}, {"code": "95886", "units": 1}],
    }))
    collection = result["collection"]
    if (collection["amount_cents"] != 0 or collection["decision"] != "hold"
            or collection["basis"] != "eligibility_unresolved" or not result["planning_provisional"]
            or collection["estimated_patient_responsibility_cents"] is not None
            or result["eligibility_verification"] != "unverified"
            or result["patient_max_cents"] is not None or result["check_ids"]
            or result["patient_given_name"] or result["patient_family_name"]
            or result.get("planning_question") or result.get("patient_question") or result.get("payer_call") is not None
            or result.get("patient_min_cents") is not None or result.get("allowed_total_cents") is not None
            or result.get("network_status") != "unknown" or result.get("benefits") is not None
            or result.get("lines")):
        raise RuntimeError("Synthetic pre-booking must hold unverified eligibility without a financial estimate or testing question")
    print("PASS synthetic pre-booking eligibility hold, unknown liability, no payer inquiry or clinical question", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("environment", choices=["staging", "production"])
    args = parser.parse_args()
    base = "https://staging.clinicforce.ai" if args.environment == "staging" else "https://app.clinicforce.ai"
    client = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def request(path, method="GET", body=None, expected=200):
        req = urllib.request.Request(base + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None,
                                     headers={"Origin": base, "Content-Type": "application/json"})
        try:
            with client.open(req, timeout=30) as response:
                if response.status != expected:
                    raise RuntimeError(f"{path}: unexpected HTTP status")
                if path == "/api/redoc" and response.geturl() != base + "/api/docs":
                    raise RuntimeError("Legacy documentation URL did not redirect to the guide")
                data = response.read()
        except urllib.error.HTTPError as exc:
            if (path == "/api/redoc" and exc.code == 308 and
                    urllib.parse.urljoin(base + path, exc.headers.get("Location", "")) == base + "/api/docs"):
                data = request("/api/docs")
                print("PASS GET /api/redoc HTTP 308 -> /api/docs", flush=True)
                return data
            raise RuntimeError(f"{path}: HTTP {exc.code}; response body withheld") from None
        print(f"PASS {method} {path} HTTP {expected}", flush=True)
        return data

    for path in ["/", "/healthz", "/readyz", "/api/docs", "/api/redoc", "/api/openapi.json"]:
        data = request(path)
        if path in {"/api/docs", "/api/redoc"} and (b'id="guide-search"' not in data or b"Staging and production releases" not in data or b"redoc.standalone" in data):
            raise RuntimeError("Expected release documentation is absent")
        if path == "/api/openapi.json" and "paths" not in json.loads(data):
            raise RuntimeError("Invalid API reference")
    sessions = json.loads(request("/api/docs/session"))
    if sessions != {"patient": False, "clinician": False}:
        raise RuntimeError("Anonymous Swagger session status is incorrect")
    try:
        request("/api/staff/session?__clinicforce_docs=1")
    except RuntimeError as exc:
        if "HTTP 401" not in str(exc):
            raise
    else:
        raise RuntimeError("Anonymous Swagger execution was not blocked")
    if args.environment == "staging":
        password = os.environ.get("STAGING_SMOKE_PASSWORD")
        if not password:
            raise RuntimeError("Configure staging-only STAGING_SMOKE_PASSWORD; authentication checks cannot be skipped")
        try:
            request("/api/staff/login", "POST", {"username": "release-qa@clinicforce.invalid", "password": password})
            staff = json.loads(request("/api/staff/session"))["staff"]
            sessions = json.loads(request("/api/docs/session"))
            if sessions != {"patient": False, "clinician": True}:
                raise RuntimeError("Swagger did not recognize the main-app clinic session")
            swagger_staff = json.loads(request("/api/staff/session?__clinicforce_docs=1"))["staff"]
            if swagger_staff["id"] != staff["id"]:
                raise RuntimeError("Swagger used a different clinic identity")
            try:
                request("/api/patient/profile?__clinicforce_docs=1")
            except RuntimeError as exc:
                if "HTTP 403" not in str(exc):
                    raise
            else:
                raise RuntimeError("Clinic session unexpectedly enabled patient Swagger execution")
            if staff["practice_id"] != "release-qa":
                raise RuntimeError("Smoke account must belong to the isolated release-qa practice")
            exercise_issue_report(base, request)
            exercise_prebooking(request)
        finally:
            request("/api/staff/logout", "POST", expected=204)
        try:
            request("/api/staff/session")
        except RuntimeError as exc:
            if "HTTP 401" not in str(exc):
                raise
        else:
            raise RuntimeError("Logout did not revoke the session")
        if json.loads(request("/api/docs/session")) != {"patient": False, "clinician": False}:
            raise RuntimeError("Swagger retained a logged-out session")
        print("PASS synthetic staff sign-in, session and logout; provider workflows require separate verification")


if __name__ == "__main__":
    main()
