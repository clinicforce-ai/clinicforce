"""Read-only service evidence for the recovery specialist, scoped to the priced visit."""


def review(current: dict, evidence: dict, lines: list[dict], day: str, context: dict) -> dict:
    """Use only the already matched patient, provider, plan and procedure evidence."""
    scope = current.get("_pricing_scope") or {}
    requirements = scope.get("requirement_evidence") or {}
    rows = scope.get("priced_rows") or {}
    inquiries = evidence.get("_prebooking_inquiry_facts") or {}
    services = []
    for line in lines:
        code, line_id = line["code"], line.get("id") or line["code"]
        priced = rows.get(line_id) or {}
        terms = priced.get("benefits") or {}
        selected = next((entry for entry in requirements.get("procedures") or []
                         if entry.get("code") == code and entry.get("id") == line_id), {})
        if not selected and len(rows) == 1:
            selected = requirements
        facts = {"code": code, "coverage": terms.get("service_coverage_confirmed"),
                 "inquiry": inquiries.get(code), "rate_found": priced.get("allowed_cents") is not None}
        for kind in ("referral", "authorization"):
            decision = selected.get(kind) or {}
            facts[kind] = {"status": decision.get("status"), "payer_indicator": terms.get(kind + "_signal"),
                           "member_check": decision.get("member_specific_check"),
                           "reason": decision.get("reason"),
                           "sources": [source.get("label") for source in decision.get("sources") or []]}
        facts["home_plan_check"] = (evidence.get("_prebooking_home_checks") or {}).get(line_id)
        if facts["inquiry"] and terms.get("authorization_signal") in {"required", "not_required"}:
            facts["inquiry"] = {**facts["inquiry"], "authorization": terms["authorization_signal"]}
        services.append(facts)
    return {"status": "service_requirements_reviewed", "date": day, "pos": context.get("place_of_service"),
            "network": current.get("network_status"), "plan": current.get("plan_name"), "services": services}
