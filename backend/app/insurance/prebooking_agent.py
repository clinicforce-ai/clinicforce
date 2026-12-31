"""Bounded tool selection for prospective eligibility recovery."""

from __future__ import annotations

import asyncio
import json
from contextlib import nullcontext
from dataclasses import dataclass, field
from time import monotonic
from typing import Awaitable, Callable

from fastapi.concurrency import run_in_threadpool
import httpx
from botocore.exceptions import BotoCoreError, ClientError
from psycopg import Error as DatabaseError

from app.insurance import prebooking_runtime
from app.logs.collection_audit import collection_event

_RETRYABLE_READS = {"review_home_plan_benefits", "discover_plan_identity", "research_plan_documents", "find_public_documents",
                    "read_public_document", "find_library_documents", "search_library_document",
                    "read_clinical_library", "read_financial_policy", "read_historical_claim_evidence",
                    "read_clinical_orders", "discover_provider_contact"}


def _choose(actions: list[str], facts: dict) -> str | None:
    response = prebooking_runtime._converse(
        [{"role": "user", "content": [{"text": json.dumps(facts, sort_keys=True)}]}], actions)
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
    scopes: set[tuple[str, str]] = field(default_factory=set)
    max_actions: int = 3
    model_used: bool = False
    stage: str = "eligibility"
    stop_reason: str = "no_available_tools"
    last_action: str = ""

    def allow_retry(self, scope: tuple[str, str]) -> None:
        retry_scope = (scope[0], scope[1] + ":source_retry")
        if retry_scope not in self.scopes:
            self.scopes.add(retry_scope)
            self.scopes.discard(scope)

    def note(self, name: str, outcome: str, start: float) -> None:
        self.attempts[name] = outcome
        self.last_action = name
        execution = prebooking_runtime.current.get()
        collection_event("prebooking_recovery_attempt", stage=self.stage, source=name, outcome=outcome,
                         step=execution.trace_step if execution else None, lease=execution.job_attempt if execution else None,
                         duration_ms=round((monotonic() - start) * 1000))

    async def run(self, actions, facts, *, report=None, stop=None, revision=None, checkpoint=None):
        for _ in range(self.max_actions):
            if stop and (reason := stop()):
                self.stop_reason = reason
                break
            available = actions() if callable(actions) else actions
            keys = {name: (name, revision(name) if revision else "") for name in available}
            names = [name for name in available if keys[name] not in self.scopes]
            if not names:
                break
            snapshot = facts() if callable(facts) else facts
            chosen = names[0]
            step_ref = None
            execution = prebooking_runtime.current.get()
            if execution:
                execution.trace_step += 1
                collection_event("prebooking_tools_offered", stage=self.stage, source="agent",
                    offered_tools=names, tool_options={name: snapshot.get("tool_inputs", {}).get(name, {}) for name in names},
                    step=execution.trace_step, lease=execution.job_attempt)
                execution.arguments = {}
                if execution.seconds_left() < 2.5:
                    self.stop_reason = "request_deadline"
                    if checkpoint:
                        await checkpoint()
                    break
                if (len(names) > 1 or any(snapshot.get("tool_inputs", {}).get(name) for name in names)
                        or snapshot.get("coverage_status") == "inactive_today" and execution.role == "eligibility_identity_specialist"):
                    proposed, step_ref = await execution.select(names, {**snapshot, "attempts": self.attempts.copy()})
                    if proposed in names:
                        chosen = proposed
            elif len(names) > 1 and not self.model_used:
                self.model_used = True
                start = monotonic()
                try:
                    proposed = await asyncio.wait_for(
                        run_in_threadpool(_choose, names, {**snapshot, "attempts": self.attempts.copy()}), 2.5)
                except Exception:
                    proposed = None
                self.note("bedrock", "selected_tool" if proposed in names else "deterministic_fallback", start)
                if proposed in names:
                    chosen = proposed
            if execution:
                options = snapshot.get("tool_inputs", {}).get(chosen) or {}
                if not prebooking_runtime.valid_input(chosen, execution.arguments, {chosen: options}):
                    execution.arguments = {key: values[0] for key, values in options.items()}
                collection_event("prebooking_tool_arguments", stage=self.stage, source=chosen,
                                 outcome="executing", tool_arguments=execution.arguments,
                                 step=execution.trace_step, lease=execution.job_attempt,
                                 reason_code="model_selected" if step_ref else "deterministic_selection")
            self.scopes.add(keys[chosen])
            start = monotonic()
            try:
                with execution.tool_exchange(step_ref, chosen) if execution else nullcontext():
                    if execution and self.stage == "financial_evidence":
                        result = await asyncio.wait_for(available[chosen](), timeout=min(75 if chosen == "discover_plan_identity" else 65 if chosen == "check_medicare_protection" else 50 if chosen in {"research_plan_documents", "read_historical_claim_evidence"} else 25, execution.seconds_left()))
                    else:
                        result = await available[chosen]()
            except asyncio.TimeoutError:
                if chosen != "discover_plan_identity" and chosen in _RETRYABLE_READS | {"targeted_service_inquiry", "targeted_category_inquiry", "check_payer_coordination",
                               "verify_secondary_benefits", "check_medicare_protection"}:
                    self.allow_retry(keys[chosen])
                self.note(chosen, "source_deadline", start)
                if execution:
                    execution.record(step_ref, "source_deadline")
                    if checkpoint:
                        await checkpoint()
                    if execution.seconds_left() < 2.5:
                        self.stop_reason = "request_deadline"
                        break
                continue
            except (httpx.HTTPError, DatabaseError, RuntimeError, ValueError, TypeError, KeyError, ImportError,
                    BotoCoreError, ClientError, OSError) as exc:
                status = (exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else
                          exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") if isinstance(exc, ClientError) else None)
                if chosen in _RETRYABLE_READS and (isinstance(exc, (httpx.RequestError, BotoCoreError, OSError)) or
                        status in {408, 429} or status is not None and status >= 500):
                    self.allow_retry(keys[chosen])
                reason = ("database_unavailable" if isinstance(exc, DatabaseError) else
                          "source_http_error" if isinstance(exc, httpx.HTTPError) else
                          "source_unavailable" if isinstance(exc, (BotoCoreError, ClientError, OSError)) else
                          "integration_error" if isinstance(exc, (RuntimeError, ImportError)) else "invalid_evidence")
                self.note(chosen, "source_error", start)
                collection_event("prebooking_evidence_rejected", stage=self.stage, source=chosen, reason_code=reason,
                                 http_status=status)
                if execution:
                    execution.record(step_ref, "source_error", {"reason": reason})
                    if checkpoint:
                        await checkpoint()
                continue
            outcome = "matched" if result is not None else "no_usable_result"
            structured = report(chosen, result) if report else {}
            outcome = structured.get("outcome", outcome)
            if execution:
                execution.record(step_ref, outcome, structured)
            self.note(chosen, outcome, start)
            if checkpoint:
                await checkpoint()
            if result is not None and stop is None:
                self.stop_reason = "evidence_validated"
                self._stopped()
                return result
        else:
            # The final action may have resolved the investigation or exhausted
            # every applicable source. Only untried scoped actions need another lease.
            reason = stop() if stop else None
            if reason:
                self.stop_reason = reason
            else:
                remaining = actions() if callable(actions) else actions
                self.stop_reason = ("tool_budget_exhausted" if any(
                    (name, revision(name) if revision else "") not in self.scopes for name in remaining)
                    else "no_available_tools")
        self._stopped()
        return None

    def _stopped(self) -> None:
        execution = prebooking_runtime.current.get()
        if execution:
            execution.note_delegated(self.stage, self.attempts, self.stop_reason)
        collection_event("prebooking_recovery_stopped", stage=self.stage, source="agent",
                         reason_code=self.stop_reason, count=len(self.scopes),
                         step=execution.trace_step if execution else None, lease=execution.job_attempt if execution else None)
