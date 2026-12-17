"""Request-scoped Bedrock Converse execution for staff and patient estimates."""
from __future__ import annotations

import asyncio
import json
import re
from contextvars import ContextVar
from dataclasses import dataclass, field
from time import monotonic
from typing import Awaitable, Callable

import boto3
from botocore.config import Config
from fastapi.concurrency import run_in_threadpool

from app.ingestion.bedrock_extractor import BEDROCK_MODEL_ID
from app.logs.collection_audit import collection_event

TOOLS = {
    "start_estimate": "Initialize the authenticated clinic, date and planned-service scope for this request.",
    "search_clinic_identity": "Look up the exact member and birth date in practice-owned historical 271s, indexed RDS demographics, linked card OCR and corroborating eCW policy records.",
    "read_ecw_policy": "Read the authorized chart's current coverage and policyholder relationship.",
    "read_ecw_history": "Find a dated completed office visit with the exact provider to determine a provisional established-patient scope.",
    "read_ecw_orders": "Resolve provisional electrodiagnostic scope using exact dated orders on the bound eCW chart.",
    "read_card_evidence": "Read bound stored cards with the clinic OCR workflow. Card data are identity and routing evidence.",
    "stedi_eligibility": "Run Stedi eligibility using the verified payer route and authorized rendering or HETS billing provider.",
    "medicare_surname_inquiry": "Use the documented HETS surname, member ID and DOB search after a correctable subscriber name rejection.",
    "check_payer_coordination": "Read Stedi coordination of benefits for a bound policy whenever the gateway supports this payer and date.",
    "insurance_discovery": "Locate a unique replacement policy or dependent relationship using validated demographics.",
    "inspect_raw_271": "Check attached raw X12 for omitted financial rows. Prefer this before more payer traffic.",
    "targeted_service_inquiry": "Request exact planned CPT and place-of-service benefits from Stedi.",
    "calculate_collection": "Match network, dated RDS rates, plan rules and protections and run the shared integer-cent calculator.",
    "retry_financial_calculation": "Reread applicable clinic rates and network rules and retry the deterministic calculation.",
    "read_clinical_library": "Recompile verified clinic policy or pricing documents for pricing if necessary.",
    "read_payer_knowledge": "Apply versioned official payer policies and identify verified provider contact and payer-specific recovery.",
    "read_transaction_diagnostics": "Read this request’s bounded, patient-safe CloudWatch failure classifications.",
}

current: ContextVar[Execution | None] = ContextVar("prebooking_agent_execution", default=None)


def _converse(messages: list[dict], names: list[str]) -> dict:
    return boto3.client("bedrock-runtime", config=Config(connect_timeout=1, read_timeout=2,
        retries={"max_attempts": 0})).converse(
        modelId=BEDROCK_MODEL_ID,
        system=[{"text": ("Select one available ClinicForce tool for the current step. All tool scope is bound "
            "by the server. Prior tool results describe verified evidence or missing evidence. Prefer existing "
            "evidence to another payer inquiry. Never supply financial values, identifiers or request arguments. "
            "A benefit's network indicator is not provider participation. Only the calculator determines money.")}],
        messages=messages, toolConfig={"tools": [{"toolSpec": {"name": name, "description": TOOLS[name],
            "inputSchema": {"json": {"type": "object", "properties": {}, "additionalProperties": False}}}}
            for name in names]},
        inferenceConfig={"temperature": 0, "maxTokens": 100},
    )


@dataclass
class Execution:
    """The model sees bounded facts; the server retains case values and tool results."""

    context: dict
    history: list[dict] = field(default_factory=list)
    unavailable: bool = False
    attempts: int = 0

    async def select(self, names: list[str], facts: dict) -> tuple[str | None, str | None]:
        if self.unavailable or self.attempts >= 8:
            return None, None
        self.attempts += 1
        message = {"role": "user", "content": [{"text": json.dumps({**self.context, **facts}, sort_keys=True)}]}
        start = monotonic()
        try:
            messages = [*self.history, message]
            if len(messages) > 1 and messages[-2]["role"] == "user":
                messages[-2:] = [{"role": "user", "content": [*messages[-2]["content"], *message["content"]]}]
            response = await asyncio.wait_for(run_in_threadpool(_converse, messages, names), 2.4)
            calls = [block["toolUse"] for block in response.get("output", {}).get("message", {}).get("content", [])
                     if isinstance(block.get("toolUse"), dict)]
            if response.get("stopReason") == "tool_use" and len(calls) == 1:
                call = calls[0]
                ref = call.get("toolUseId")
                if (call.get("name") in names and call.get("input") == {}
                        and isinstance(ref, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", ref)):
                    # Echo only the validated tool-use block. Model text is discarded.
                    self.history = [*messages, {"role": "assistant", "content": [{"toolUse": {
                        "toolUseId": ref, "name": call["name"], "input": {}}}]}]
                    return call["name"], ref
        except Exception:
            self.unavailable = True
        finally:
            collection_event("prebooking_agent_invocation", stage="prebooking", source="bedrock",
                outcome="deterministic_fallback" if self.unavailable else "complete",
                duration_ms=round((monotonic() - start) * 1000))
        return None, None

    def record(self, ref: str | None, outcome: str) -> None:
        if ref:
            self.history.append({"role": "user", "content": [{"toolResult": {"toolUseId": ref,
                "content": [{"json": {"outcome": outcome}}]}}]})

    async def required(self, name: str, action: Callable[[], Awaitable], **facts):
        _, ref = await self.select([name], facts)
        try:
            result = await action()
        except Exception:
            self.record(ref, "source_error")
            raise
        outcome = "received" if result is not None else "no_evidence"
        if isinstance(result, dict) and "collection" in result:
            outcome = ("amount_supported" if result["collection"].get("amount_cents") is not None
                       else "more_evidence_required")
        self.record(ref, outcome)
        collection_event("prebooking_agent_tool", stage="prebooking", source=name, outcome=outcome)
        return result


async def required(name: str, action: Callable[[], Awaitable], **facts):
    execution = current.get()
    return await execution.required(name, action, **facts) if execution else await action()
