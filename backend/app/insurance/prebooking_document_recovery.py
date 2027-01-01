"""Request-local official and clinic document search handles for Bedrock."""
from __future__ import annotations

from fastapi.concurrency import run_in_threadpool

from app.logs.collection_audit import collection_event
from app.insurance import commercial, cpt_rules, prebooking_document_rules, prebooking_library, prebooking_public_plans, prebooking_runtime


class DocumentRecovery:
    def __init__(self, practice: str, payer: dict, payload: dict, day: str):
        self.practice, self.payer, self.payload, self.day = practice, payer, payload, day
        self.clinic: dict | None = None
        self.public: dict | None = None
        self.public_general_searched = False
        self.searched: dict[str, set] = {"clinic": set(), "public": set()}
        self.results: dict = {}
        self.rules: dict = {}
        self.applied: list[dict] = []
        self.topics = ["cost_sharing"]
        self.codes = []
        self.sections = ["general", "specialist", "diagnostic", "primary_care", "telehealth"]
        self.rate_query = None
        self.rate_status = None
        self.rate_evidence = None
        self.rate_key = None
        self.claim_scope = None
        self.diagnostic_claims = False
        self.claim_key = None
        self.reviewed_documents = set()
        self.claim_evidence = None
        self.home_review = None
        self.product = commercial.plan_details(payload)

    async def review_home_benefits(self):
        from app.insurance import prebooking_home_benefits
        codes = [row["code"] for row in self.payload["_prebooking_home_checks"].values()]
        self.home_review, results = await run_in_threadpool(
            prebooking_home_benefits.research, self.payload, self.day, codes)
        self.results.update(results)
        collection_event("prebooking_document_catalog", stage="financial_evidence", source="home_plan",
                         outcome=self.home_review["status"], count=len(results))
        return None

    async def catalog_clinic(self):
        self.clinic = await run_in_threadpool(prebooking_library.document_catalog,
                                             self.practice, self.payer, self.payload)
        from app.insurance import prebooking_home_benefits
        if scope := prebooking_home_benefits.home_scope(self.payload):
            home = await run_in_threadpool(prebooking_library.document_catalog, self.practice,
                {"displayName": scope["name"], "stediId": scope["route"]}, self.payload)
            known = {item["id"] for item in self.clinic.values()}
            self.clinic.update({"home_" + key: item for key, item in home.items() if item["id"] not in known})
        collection_event("prebooking_document_catalog", stage="financial_evidence", source="clinic_library",
                         outcome="catalog_read", count=len(self.clinic))
        return None

    async def catalog_public(self):
        from app.insurance import prebooking_public_programs
        exact = prebooking_public_programs.documents(self.payload, self.payer, self.day)
        if self.public is None and prebooking_public_programs.catalog_scope(self.payload, self.day):
            exact.update(await run_in_threadpool(prebooking_public_programs.catalog_documents,
                                                  self.payload, self.payer, self.day))
            self.public_general_searched = True
        if self.public is None and (exact or self.public_general_searched):
            self.public = exact
        else:
            discovered = await run_in_threadpool(prebooking_public_plans.discover_documents,
                self.payer["displayName"], self.product.get("names") or [], self.day[:4], self.payer)
            self.public = {**exact, **{handle: document for handle, document in discovered.items()
                                       if document.get("url") not in {row["url"] for row in exact.values()}}}
            self.public_general_searched = True
        collection_event("prebooking_document_catalog", stage="financial_evidence", source="public_publisher",
                         outcome="catalog_read", count=len(self.public))
        return None

    def exact_commercial_pending(self) -> str | None:
        """Prioritize free official catalogue coverage evidence before a paid detail check."""
        from app.insurance import prebooking_public_programs
        if not prebooking_public_programs.catalog_scope(self.payload, self.day):
            return None
        if self.public is None:
            return "find_public_documents"
        if self.pending("public"):
            return "read_public_document"
        return None

    def set_topics(self, gaps: set, lines: list[dict] | None = None, provider: dict | None = None,
                   pos: str | None = None) -> None:
        aliases = {"billing_protection": "secondary_coverage", "payer_requirements": "service_limits",
                   "clinic_rate": "pricing", "payer_allowance": "pricing", "provider_network": "network",
                   "service_coverage": "service_limits", "calculation_evidence": "cost_sharing",
                   "clinic_collection_policy": "collection_authority", "payer_cost_estimator": "collection_authority"}
        topics = {aliases.get(gap, gap) for gap in gaps}
        if gaps & {"cost_sharing", "deductible", "payer_allowance", "clinic_rate"}:
            topics.add("collection_authority")
        self.topics = sorted(topics & prebooking_public_plans._TOPICS.keys()) or ["deductible", "out_of_pocket"]
        if lines is not None:
            self.codes = list(dict.fromkeys(line["code"] for line in lines))
            from app.insurance.provider_specialty import office_role
            sections = ["general"]
            if any(cpt_rules.service_definition(line["code"])["group"] == "visit" for line in lines):
                role = office_role((provider or {}).get("roles") or [])
                sections.extend([role] if role in {"specialist", "primary_care"} else ["specialist", "primary_care"])
            if any(cpt_rules.service_definition(line["code"])["group"] != "visit" for line in lines):
                sections.append("diagnostic")
            if pos in {"02", "10"}:
                sections.append("telehealth")
            self.sections = sections

    def pending(self, source: str) -> list[str]:
        catalog = self.clinic if source == "clinic" else self.public
        return [handle for handle in catalog or {} if any(f"{handle}:{topic}:{section}" not in self.searched[source]
                                                        for topic in self.topics for section in self.sections)]

    async def read(self, source: str):
        catalog = self.clinic if source == "clinic" else self.public
        pending = self.pending(source)
        if not pending or not catalog:
            return None
        execution = prebooking_runtime.current.get()
        args = execution.arguments if execution else {}
        handle = args.get("document") if args.get("document") in pending else pending[0]
        remaining = [(topic, section) for topic in self.topics for section in self.sections
                     if f"{handle}:{topic}:{section}" not in self.searched[source]]
        requested = args.get("topic"), args.get("section", "general")
        topic, section = requested if requested in remaining else remaining[0]
        collection_event("prebooking_document_query", stage="financial_evidence",
                         source="search_library_document" if source == "clinic" else "read_public_document",
                         tool_arguments={"document": handle, "topic": topic, "section": section})
        if source == "clinic":
            # Read and checksum the selected document once for all currently
            # relevant scope queries. New topics remain available as gaps change.
            other_scopes = [scope for scope in remaining if scope != (topic, section)]
            found = await run_in_threadpool(prebooking_library.search_document, self.practice, catalog[handle], topic, section,
                                            additional_scopes=other_scopes, codes=self.codes)
        else:
            found = await run_in_threadpool(prebooking_public_plans.read_document, self.payer["displayName"], catalog[handle], topic, section, self.payer)
        if found.get("catalog_complete") or catalog[handle].get("official_catalog"):
            self.searched[source].update(f"{handle}:{field}:{scope}" for field in prebooking_public_plans._TOPICS for scope in self.sections)
        if not found.get("ocr_pages_pending") or found.get("passages"):
            self.searched[source].update(f"{handle}:{field}:{scope}" for field, scope in
                                         found.get("searched_scopes", [(topic, section)]))
        if found.get("status") == "read" and section == "general" and not found.get("passages") and not found.get("ocr_pages_pending"):
            self.searched[source].update(f"{handle}:{topic}:{scope}" for scope in self.sections)
        if found.get("status") in {"document_changed", "checksum_mismatch", "publisher_unknown", "publisher_scope_mismatch"}:
            self.searched[source].update(f"{handle}:{field}:{scope}" for field in self.topics for scope in self.sections)
        self.results[f"{source}:{handle}:{topic}:{section}"] = found
        collection_event("prebooking_document_evidence", stage="financial_evidence", source=source,
                         outcome=found.get("status"), count=len(found.get("passages") or []),
                         evidence_digest=found.get("sha256"), tool_arguments={"document": handle, "topic": topic, "section": section})
        return None

    def validated_rules(self, payload: dict, identifier: str | None, lines: list[dict], provider: dict,
                        pos: str | None, network: str | None) -> dict:
        self.rules = {handle: rule for handle, rule in prebooking_document_rules.candidates(
            self.results, payload, identifier, self.day, lines, provider, pos, product=self.product).items()
            if rule.get("network") == network and rule not in self.applied}
        for handle, document in self.results.items():
            review_key = (handle, identifier, str(self.product.get("group_number")), str(self.product.get("plan_number")))
            if review_key in self.reviewed_documents or document.get("status") != "read":
                continue
            self.reviewed_documents.add(review_key)
            bound = prebooking_document_rules._bound(document, self.product, identifier, self.day, payload)
            accepted = any(any(source.get("document_handle") == handle for source in rule.get("sources", [])) for rule in self.rules.values())
            collection_event("prebooking_document_rule_review", stage="financial_evidence", source="validated_document",
                outcome="accepted" if accepted else "rejected",
                reason_code="document_rule_scoped" if accepted else "document_conditions_incomplete" if bound else "document_product_or_period_unbound",
                evidence_digest=document.get("sha256"))
        return self.rules

    def select_rule(self, handle: str | None, evidence: dict) -> dict | None:
        if not self.rules:
            return None
        candidate = self.rules.get(handle) or next(iter(self.rules.values()))
        self.applied.append(candidate)
        if candidate.get("kind") == "accumulator_scope":
            existing = evidence.get("_prebooking_family_rules") or {}
            key = f"{candidate['code']}:{candidate['accumulator']}:{candidate['network']}"
            previous = existing.get(key)
            if previous and previous.get("mode") != candidate["mode"]:
                return {**evidence, "_prebooking_family_rules": {**existing, key: {**candidate, "mode": "conflict"}}}
            return {**evidence, "_prebooking_family_rules": {**existing, key: candidate}}
        existing = evidence.get("_prebooking_document_rules") or {}
        prior = existing.get(candidate["code"])
        if prior and any(prior.get(key) != candidate.get(key) for key in (
                "kind", "network", "copay_cents", "coinsurance_percent", "deductible_applies", "period", "cost_share_sequence")):
            return {**evidence, "_prebooking_document_conflicts": sorted(set(evidence.get("_prebooking_document_conflicts") or []) | {candidate["code"]}), "_prebooking_document_rules": existing}
        if prior:
            candidate = {**candidate, "sources": prior["sources"] + [source for source in candidate["sources"]
                                                                    if source not in prior["sources"]]}
        return {**evidence, "_prebooking_document_rules": {**existing, candidate["code"]: candidate}}

    def configure_rates(self, gaps: set, context: dict, lines: list[dict], details: dict, registered: dict, client, network: str) -> None:
        from app.insurance import prebooking_public_rates
        execution = prebooking_runtime.current.get()
        previous_names = self.product.get("names")
        self.product = commercial.plan_details(self.payload)
        if self.public == {} and previous_names != self.product.get("names"):
            self.public = None
            self.public_general_searched = False
        # A current chart-bound policy may fill a missing group/plan identifier
        # for document matching, but cannot replace a conflicting payer value.
        from app.insurance import identity, prebooking_ecw
        if (registered.get("source") and identity.normalized(registered.get("member_id")) == identity.normalized(details.get("member_id"))
                and prebooking_ecw.matches_payer(registered.get("insurer_text") or "", self.payer)):
            for field, kind in (("group_number", "group"), ("plan_number", "plan")):
                values = {str(row.get("value") or "") for row in registered.get("plan_classes") or [] if row.get("type") == kind and row.get("value")}
                if len(values) == 1 and not self.product.get(field):
                    self.product[field] = next(iter(values))
        details["_prebooking_rate_product"] = self.product
        home = self.payload.get("_prebooking_home_checks") or {}
        from app.insurance import cpt_rules
        diagnostic_lines = [line for line in lines if line["id"] in home
                            or cpt_rules.service_definition(line["code"]).get("role") == "diagnostic_test"]
        self.diagnostic_claims = bool(diagnostic_lines and gaps & {
            "cost_sharing", "deductible", "service_coverage", "out_of_pocket", "calculation_evidence"})
        history_lines = diagnostic_lines if self.diagnostic_claims else lines
        needs_claims = self.diagnostic_claims or gaps & {"clinic_rate", "payer_allowance"}
        self.claim_scope = (details, registered, context, history_lines, getattr(client, "transport", None)) if context and needs_claims else None
        self.rate_query = (prebooking_public_rates.scope(self.payer, self.product, context, self.day, lines, network)
                           if gaps & {"clinic_rate", "payer_allowance"} and context and execution and execution.job_id else None)
        key = prebooking_public_rates.fingerprint(self.rate_query) if self.rate_query else None
        if key != self.rate_key:
            self.rate_key, self.rate_status, self.rate_evidence = key, None, None
        import hashlib
        chart = (registered.get("source") or {}).get("_patient_id")
        claim_key = hashlib.sha256(repr((chart, self.product, context, history_lines, self.day, home, self.diagnostic_claims)).encode()).hexdigest()
        if claim_key != self.claim_key:
            self.claim_key, self.claim_evidence = claim_key, None

    async def research_rates(self):
        from app.core import prebooking_public_rate_store
        from app.insurance import prebooking_public_rates
        row = await run_in_threadpool(prebooking_public_rate_store.enqueue,
                                     prebooking_public_rates.fingerprint(self.rate_query), self.rate_query)
        self.rate_evidence = row.get("result")
        self.rate_status = row["state"] if row["state"] != "complete" else (self.rate_evidence or {}).get("status", "complete")
        collection_event("prebooking_public_rate_research", stage="financial_evidence", source="public_rate_file",
                         outcome=self.rate_status)
        return None

    async def historical_claims(self):
        from app.insurance import prebooking_claim_evidence
        details, registered, context, lines, transport = self.claim_scope
        if self.diagnostic_claims:
            self.claim_evidence = await prebooking_claim_evidence.diagnostic_history(
                self.practice, details, registered, self.payer, context, lines, self.day, product=self.product,
                transport=transport)
        else:
            self.claim_evidence = await prebooking_claim_evidence.read(self.practice, details, registered,
                self.payer, context, lines, self.day, product=self.product, transport=transport)
        if self.diagnostic_claims:
            collection_event("prebooking_ecw_claim_access", stage="financial_evidence", source="ecw",
                             outcome=self.claim_evidence.get("claim_search") or self.claim_evidence.get("status"),
                             reason_code=self.claim_evidence.get("charge_search"),
                             count=self.claim_evidence.get("encounters_checked"))
        collection_event("prebooking_historical_claim_evidence", stage="financial_evidence", source="historical_claims",
                         outcome=self.claim_evidence.get("status"), count=self.claim_evidence.get("transactions_checked"))
        return None

    def restore_historical_rates(self, details: dict) -> bool:
        details["_prebooking_historical_rate_references"] = (self.claim_evidence or {}).get("matched_references") or []
        return bool(details["_prebooking_historical_rate_references"])

    async def historical_claims_and_reprice(self, details, reprice):
        await self.historical_claims()
        if self.restore_historical_rates(details):
            return await reprice()
        return None

    def actions(self, *, historical_claims=None, prioritize_home=False, scopes=()) -> dict:
        tools = {}
        if prioritize_home and self.payload.get("_prebooking_home_checks") and self.home_review is None:
            tools["review_home_plan_benefits"] = self.review_home_benefits
        if self.claim_scope and self.claim_evidence is None:
            tools["read_historical_claim_evidence"] = historical_claims or self.historical_claims
        if prioritize_home and self.payload.get("_prebooking_home_checks"):
            pending = {name: action for name, action in tools.items() if (name, self.revision(name)) not in scopes}
            if pending:
                return pending
        if self.rate_query and self.rate_status in {None, "pending"}:
            tools["research_public_rates"] = self.research_rates
        if self.clinic is None:
            tools["find_library_documents"] = self.catalog_clinic
        elif self.pending("clinic"):
            tools["search_library_document"] = lambda: self.read("clinic")
        if self.public is None or not self.pending("public") and not self.public_general_searched:
            tools["find_public_documents"] = self.catalog_public
        elif self.pending("public"):
            tools["read_public_document"] = lambda: self.read("public")
        return tools

    def tool_inputs(self) -> dict:
        tools = {name: {"document": self.pending(source), "topic": self.topics,
                       "section": self.sections}
                for name, source in (("search_library_document", "clinic"), ("read_public_document", "public"))
                if self.pending(source)}
        if self.rules:
            tools["apply_document_rule"] = {"rule": list(self.rules)}
        return tools

    def facts(self) -> dict:
        return {"home_plan_research": self.home_review, "public_rate_research": self.rate_status, "public_rate_evidence": self.rate_evidence, "historical_claim_evidence": self.claim_evidence, "clinic_documents": {key: {"kind": row["kind"], "effective_from": row.get("effective_from")}
                                     for key, row in (self.clinic or {}).items()},
                "public_documents": self.public or {}, "validated_document_rules": self.rules, "document_evidence": {handle: {key: value for key, value in result.items()
                    if key not in {"cover", "first_page"}} for handle, result in self.results.items()}}

    def snapshot(self) -> dict:
        return {"clinic": self.clinic, "public": self.public, "public_general_searched": self.public_general_searched, "results": self.results,
                "searched": {source: sorted(handles) for source, handles in self.searched.items()}, "applied": self.applied,
                "rate_status": self.rate_status, "rate_evidence": self.rate_evidence, "rate_key": self.rate_key,
                "claim_evidence": self.claim_evidence, "claim_key": self.claim_key, "home_review": self.home_review}

    def restore(self, prior: dict) -> None:
        self.clinic, self.public = prior.get("clinic"), prior.get("public")
        self.public_general_searched = prior.get("public_general_searched", self.public is not None)
        self.results = prior.get("results") or {}
        self.applied = prior.get("applied") or []
        self.rate_status = prior.get("rate_status")
        self.rate_evidence = prior.get("rate_evidence")
        self.rate_key = prior.get("rate_key")
        self.claim_key = prior.get("claim_key")
        self.claim_evidence = prior.get("claim_evidence")
        self.home_review = prior.get("home_review")
        self.searched = {source: set((prior.get("searched") or {}).get(source, []))
                         for source in ("clinic", "public")}

    def revision(self, name: str) -> str:
        if name == "review_home_plan_benefits":
            return str(sorted((self.payload.get("_prebooking_home_checks") or {}).keys()))
        if name == "find_public_documents":
            return str((self.public is not None, self.public_general_searched))
        if name == "read_historical_claim_evidence":
            return self.claim_key or ""
        if name == "research_public_rates":
            # On the next lease poll the same durable research job.
            from app.insurance import prebooking_public_rates
            return prebooking_public_rates.fingerprint(self.rate_query) if self.rate_query else ""
        if name == "apply_document_rule":
            return str(len(self.applied))
        if name in {"search_library_document", "read_public_document"}:
            source = "clinic" if name == "search_library_document" else "public"
            pending_ocr = [(key, result.get("ocr_pages_pending")) for key, result in self.results.items() if key.startswith(source + ":")]
            return str((sorted(self.searched[source]), sorted(pending_ocr)))
        return ""
