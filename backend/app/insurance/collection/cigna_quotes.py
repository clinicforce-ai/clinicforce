"""Apply the supported Cigna refundable office quote rules in order."""

from app.insurance.cigna_clinic_quote import apply_collection
from app.insurance.collection.cigna_ppo_deductible_quote import apply as apply_ppo_quote


def requires_estimate(result: dict, basis: str) -> bool:
    """The Cigna cost-estimator requirement concerns deductible/coinsurance advances."""
    fixed = {"ecw_billing_note", "office_copay", "cigna_refundable_office_copay"}
    if result.get("prebooking"):
        fixed.add("diagnostic_day_copay")
    return "cigna" in str(result.get("payer") or "").casefold() and basis not in fixed


def apply(result: dict, guidance: dict, review: dict | None, assumptions: list[str], *, safe: bool) -> None:
    apply_ppo_quote(result, guidance, review, assumptions, safe=safe)
    apply_collection(result, guidance, review, assumptions, safe=safe)
