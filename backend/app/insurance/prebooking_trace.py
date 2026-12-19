"""Audit actual deterministic line evidence without logging clinical identifiers."""
from app.insurance import prebooking_runtime
from app.logs.collection_audit import collection_event


def calculation(result):
    execution = prebooking_runtime.current.get()
    context = {'step': execution.trace_step, 'lease': execution.job_attempt} if execution else {}
    for row in ((result.get('_pricing_scope') or {}).get('priced_rows') or {}).values():
        terms, computed = row.get('benefits') or {}, row.get('calculation') or {}
        selected = [*(terms.get('selected_benefit_ids') or []), *(terms.get(key) for key in ('copay_id', 'deductible_id', 'oop_id'))]
        selected = [part for value in selected if isinstance(value, str) for part in value.split('+')]
        collection_event('prebooking_calculation_line', stage='financial_evidence', source='calculator',
            outcome='calculated' if computed else 'unresolved', count=len(row.get('issues') or []),
            basis=row.get('allowed_basis'), evidence_paths=selected, tool_arguments={'line': row.get('id')},
            financial_values={**terms, **computed, 'allowed_cents': row.get('allowed_cents')}, **context)
        if outcome_range := row.get('arrival_cost_share_range'):
            paths = [part for value in outcome_range.get('benefit_evidence_ids') or []
                     if isinstance(value, str) for part in value.split('+')]
            collection_event('prebooking_counterfactual_range', stage='financial_evidence', source='calculator',
                outcome='invariant' if outcome_range.get('invariant') else 'range', basis=outcome_range.get('rate_basis'),
                evidence_paths=paths, tool_arguments={'line': row.get('id')},
                financial_values={key: outcome_range.get(key) for key in ('minimum_cents', 'maximum_cents')}, **context)
        if percentage_floor := row.get('arrival_percentage_floor'):
            paths = [part for value in percentage_floor.get('benefit_evidence_ids') or []
                     if isinstance(value, str) for part in value.split('+')]
            collection_event('prebooking_percentage_reference_floor', stage='financial_evidence', source='calculator',
                outcome='bounded', basis=percentage_floor['rate_basis'], evidence_paths=paths,
                tool_arguments={'line': row.get('id')}, financial_values={
                    'minimum_cents': percentage_floor['amount_cents'], 'allowed_cents': percentage_floor['allowed_cents'],
                    'coinsurance_percent': percentage_floor['percent'], 'oop_floor_cents': percentage_floor['oop_floor_cents'],
                    'encounter_upper_cents': percentage_floor['encounter_upper_cents']}, **context)
        if office_floor := row.get('arrival_office_scope_floor'):
            collection_event('prebooking_office_scope_range', stage='financial_evidence', source='calculator',
                outcome='invariant' if office_floor['minimum_cents'] == office_floor['maximum_cents'] else 'range',
                evidence_paths=office_floor['benefit_evidence_ids'], tool_arguments={'line': row.get('id')},
                financial_values={key: office_floor[key] for key in ('minimum_cents', 'maximum_cents')}, **context)
        for key, reason in [('diagnosis_unverified_ids', 'diagnosis_applicability'), ('diagnosis_rejected_ids', 'diagnosis_mismatch'),
                            ('oop_remaining_conflict_ids', 'oop_balance_conflict'), ('excluded_service_evidence_ids', 'service_scope_mismatch')]:
            if paths := terms.get(key):
                collection_event('prebooking_calculation_evidence', stage='financial_evidence', source='calculator',
                    reason_code=reason, evidence_paths=paths, count=len(paths), tool_arguments={'line': row.get('id')}, **context)
    collection = result.get('collection') or {}
    collection_event('prebooking_calculation_total', stage='financial_evidence', source='calculator',
        basis=collection.get('basis'), amount_cents=collection.get('amount_cents'),
        count=len(result.get('financial_gaps') or []), **context)
