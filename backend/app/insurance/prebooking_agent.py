"""Bounded tool selection for prospective eligibility recovery."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from time import monotonic
from typing import Awaitable, Callable

from fastapi.concurrency import run_in_threadpool
import httpx
from psycopg import Error as DatabaseError

from app.insurance import prebooking_runtime
from app.logs.collection_audit import collection_event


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

    def note(self, name: str, outcome: str, start: float) -> None:
        self.attempts[name] = outcome
        collection_event("prebooking_recovery_attempt", stage=self.stage, source=name, outcome=outcome,
                         duration_ms=round((monotonic() - start) * 1000))

    async def run(self, actions, facts, *, report=None, stop=None, revision=None):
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
                if execution.seconds_left() < 2.5:
                    self.stop_reason = "request_deadline"
                    break
                if len(names) > 1:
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
            self.scopes.add(keys[chosen])
            start = monotonic()
            try:
                if execution and self.stage == "financial_evidence":
                    result = await asyncio.wait_for(available[chosen](), timeout=min(25, execution.seconds_left()))
                else:
                    result = await available[chosen]()
            except asyncio.TimeoutError:
                self.note(chosen, "source_deadline", start)
                if execution:
                    execution.record(step_ref, "source_deadline")
                    if execution.seconds_left() < 2.5:
                        self.stop_reason = "request_deadline"
                        break
                continue
            except (httpx.HTTPError, DatabaseError, RuntimeError, ValueError, TypeError, KeyError):
                self.note(chosen, "source_error", start)
                if execution:
                    execution.record(step_ref, "source_error")
                continue
            outcome = "matched" if result is not None else "no_usable_result"
            structured = report(chosen, result) if report else {}
            outcome = structured.get("outcome", outcome)
            if execution:
                execution.record(step_ref, outcome, structured)
            self.note(chosen, outcome, start)
            if result is not None and stop is None:
                self.stop_reason = "evidence_validated"
                self._stopped()
                return result
        else:
            self.stop_reason = "tool_budget_exhausted"
        self._stopped()
        return None

    def _stopped(self) -> None:
        collection_event("prebooking_recovery_stopped", stage=self.stage, source="agent",
                         reason_code=self.stop_reason, count=len(self.scopes))
