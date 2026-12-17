"""Bounded tool selection for prospective eligibility recovery."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from time import monotonic
from typing import Awaitable, Callable

import boto3
from botocore.config import Config
from fastapi.concurrency import run_in_threadpool

from app.ingestion.bedrock_extractor import BEDROCK_MODEL_ID
from app.logs.collection_audit import collection_event

_TOOL_DESCRIPTIONS = {
    "medicare_surname_inquiry": "Use the documented HETS surname, member ID, and DOB search for a subscriber name rejection.",
    "search_clinic_identity": "Recheck practice-owned historical 271, patient policies, card and eCW evidence for a corrected identity.",
    "insurance_discovery": "Look up a unique replacement policy or dependent relationship by validated demographics.",
    "alternative_coverage": "Check an authorized production integration for the same patient, payer, and date.",
}


def _choose(actions: list[str], facts: dict) -> str | None:
    response = boto3.client("bedrock-runtime", config=Config(
        connect_timeout=1, read_timeout=2, retries={"max_attempts": 0})).converse(
            modelId=BEDROCK_MODEL_ID,
            system=[{"text": "Choose one available client tool. Prefer a valid correction when payer evidence "
                             "indicates a correctable request. Prefer another eligible source for unavailable "
                             "coverage. The tool executor handles all identifiers, validation and pricing."}],
            messages=[{"role": "user", "content": [{"text": json.dumps(facts, sort_keys=True)}]}],
            toolConfig={"tools": [{"toolSpec": {"name": name, "description": _TOOL_DESCRIPTIONS[name],
                "inputSchema": {"json": {"type": "object", "properties": {}, "additionalProperties": False}}}}
                for name in actions]},
            inferenceConfig={"temperature": 0, "maxTokens": 120},
        )
    if response.get("stopReason") != "tool_use":
        return None
    calls = [block["toolUse"] for block in response["output"]["message"]["content"] if "toolUse" in block]
    if len(calls) == 1 and calls[0].get("name") in actions and calls[0].get("input") == {}:
        return calls[0]["name"]
    return None


@dataclass
class Recovery:
    """The current check owns the state and the exact allowed tool arguments."""

    attempts: dict[str, str] = field(default_factory=dict)
    max_actions: int = 3
    model_used: bool = False

    def note(self, name: str, outcome: str, start: float) -> None:
        self.attempts[name] = outcome
        collection_event("prebooking_recovery_attempt", stage="eligibility", source=name, outcome=outcome,
                         duration_ms=round((monotonic() - start) * 1000))

    async def run(self, actions: dict[str, Callable[[], Awaitable]], facts: dict):
        for _ in range(self.max_actions):
            names = [name for name in actions if name not in self.attempts]
            if not names:
                return None
            chosen = names[0]
            if len(names) > 1 and not self.model_used:
                self.model_used = True
                start = monotonic()
                try:
                    proposed = await asyncio.wait_for(
                        run_in_threadpool(_choose, names, {**facts, "attempts": self.attempts.copy()}), 2.5)
                except Exception:
                    proposed = None
                self.note("bedrock", "selected_tool" if proposed in names else "deterministic_fallback", start)
                if proposed in names:
                    chosen = proposed
            start = monotonic()
            result = await actions[chosen]()
            self.note(chosen, "matched" if result is not None else "no_usable_result", start)
            if result is not None:
                return result
        return None
