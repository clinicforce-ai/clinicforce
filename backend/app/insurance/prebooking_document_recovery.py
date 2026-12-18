"""Request-local official and clinic document search handles for Bedrock."""
from __future__ import annotations

from fastapi.concurrency import run_in_threadpool

from app.insurance import commercial, prebooking_document_rules, prebooking_library, prebooking_public_plans, prebooking_runtime


class DocumentRecovery:
    def __init__(self, practice: str, payer: dict, payload: dict, day: str):
        self.practice, self.payer, self.payload, self.day = practice, payer, payload, day
        self.clinic: dict | None = None
        self.public: dict | None = None
        self.searched: dict[str, set] = {"clinic": set(), "public": set()}
        self.results: dict = {}
        self.rules: dict = {}
        self.applied: list[dict] = []
        self.topics = ["cost_sharing"]

    async def catalog_clinic(self):
        self.clinic = await run_in_threadpool(prebooking_library.document_catalog,
                                             self.practice, self.payer, self.payload)
        return None

    async def catalog_public(self):
        self.public = await run_in_threadpool(prebooking_public_plans.discover_documents,
            self.payer["displayName"], commercial.plan_details(self.payload).get("names") or [], self.day[:4])
        return None

    def set_topics(self, gaps: set) -> None:
        aliases = {"billing_protection": "secondary_coverage", "payer_requirements": "service_limits",
                   "clinic_rate": "pricing", "payer_allowance": "pricing", "provider_network": "network",
                   "service_coverage": "service_limits", "calculation_evidence": "cost_sharing"}
        topics = {aliases.get(gap, gap) for gap in gaps}
        self.topics = sorted(topics & prebooking_public_plans._TOPICS.keys()) or ["deductible", "out_of_pocket"]

    def pending(self, source: str) -> list[str]:
        catalog = self.clinic if source == "clinic" else self.public
        return [handle for handle in catalog or {} if any(f"{handle}:{topic}" not in self.searched[source]
                                                        for topic in self.topics)]

    async def read(self, source: str):
        catalog = self.clinic if source == "clinic" else self.public
        pending = self.pending(source)
        if not pending or not catalog:
            return None
        execution = prebooking_runtime.current.get()
        args = execution.arguments if execution else {}
        handle = args.get("document") if args.get("document") in pending else pending[0]
        remaining = [topic for topic in self.topics if f"{handle}:{topic}" not in self.searched[source]]
        topic = args.get("topic") if args.get("topic") in remaining else remaining[0]
        section = args.get("section", "general")
        self.searched[source].add(f"{handle}:{topic}")
        from app.logs.collection_audit import collection_event
        collection_event("prebooking_document_query", stage="financial_evidence",
                         source="search_library_document" if source == "clinic" else "read_public_document",
                         tool_arguments={"document": handle, "topic": topic, "section": section})
        if source == "clinic":
            found = await run_in_threadpool(prebooking_library.search_document, self.practice, catalog[handle], topic, section)
        else:
            found = await run_in_threadpool(prebooking_public_plans.read_document, self.payer["displayName"], catalog[handle], topic, section)
        self.results[f"{source}:{handle}:{topic}"] = found
        return None

    def validated_rules(self, payload: dict, identifier: str | None, lines: list[dict], provider: dict,
                        pos: str | None, network: str | None) -> dict:
        self.rules = {handle: rule for handle, rule in prebooking_document_rules.candidates(
            self.results, payload, identifier, self.day, lines, provider, pos).items()
            if rule.get("network") == network and rule not in self.applied}
        return self.rules

    def select_rule(self, handle: str | None, evidence: dict) -> dict | None:
        if not self.rules:
            return None
        candidate = self.rules.get(handle) or next(iter(self.rules.values()))
        self.applied.append(candidate)
        existing = evidence.get("_prebooking_document_rules") or {}
        prior = existing.get(candidate["code"])
        if prior and any(prior.get(key) != candidate.get(key) for key in (
                "network", "copay_cents", "coinsurance_percent", "deductible_applies", "period", "cost_share_sequence")):
            return {**evidence, "_prebooking_document_conflicts": sorted(set(evidence.get("_prebooking_document_conflicts") or []) | {candidate["code"]}), "_prebooking_document_rules": existing}
        if prior:
            candidate = {**candidate, "sources": prior["sources"] + [source for source in candidate["sources"]
                                                                    if source not in prior["sources"]]}
        return {**evidence, "_prebooking_document_rules": {**existing, candidate["code"]: candidate}}

    def actions(self) -> dict:
        tools = {}
        if self.clinic is None:
            tools["find_library_documents"] = self.catalog_clinic
        elif self.pending("clinic"):
            tools["search_library_document"] = lambda: self.read("clinic")
        if self.public is None:
            tools["find_public_documents"] = self.catalog_public
        elif self.pending("public"):
            tools["read_public_document"] = lambda: self.read("public")
        return tools

    def tool_inputs(self) -> dict:
        tools = {name: {"document": self.pending(source), "topic": self.topics,
                       "section": ["general", "specialist", "diagnostic", "primary_care", "telehealth"]}
                for name, source in (("search_library_document", "clinic"), ("read_public_document", "public"))
                if self.pending(source)}
        if self.rules:
            tools["apply_document_rule"] = {"rule": list(self.rules)}
        return tools

    def facts(self) -> dict:
        return {"clinic_documents": {key: {"kind": row["kind"], "effective_from": row.get("effective_from")}
                                     for key, row in (self.clinic or {}).items()},
                "public_documents": self.public or {}, "validated_document_rules": self.rules, "document_evidence": {handle: {key: value for key, value in result.items()
                    if key != "cover"} for handle, result in self.results.items()}}

    def snapshot(self) -> dict:
        return {"clinic": self.clinic, "public": self.public, "results": self.results,
                "searched": {source: sorted(handles) for source, handles in self.searched.items()}, "applied": self.applied}

    def restore(self, prior: dict) -> None:
        self.clinic, self.public = prior.get("clinic"), prior.get("public")
        self.results = prior.get("results") or {}
        self.applied = prior.get("applied") or []
        self.searched = {source: set((prior.get("searched") or {}).get(source, []))
                         for source in ("clinic", "public")}

    def revision(self, name: str) -> str:
        if name == "apply_document_rule":
            return str(len(self.applied))
        if name in {"search_library_document", "read_public_document"}:
            return ",".join(sorted(self.searched["clinic" if name == "search_library_document" else "public"]))
        return ""
