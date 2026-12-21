"""Reconcile exact issuer and verified administrator receipts before paid service inquiries."""
from app.insurance import commercial, identity, prebooking, prebooking_bootstrap, prebooking_recovery
from app.insurance import prebooking_runtime, prebooking_transaction_lookup


async def check(client, details, payer, provider, inquiry_date, check_ids, category, payload, api_key):
    execution = prebooking_runtime.current.get()
    alternate = None
    checked_alternate = False
    # A separately verified home/administrator route can already have the
    # selected service receipt. Inspect exact scopes before submitting to the
    # active issuer, which remains the first route for a fresh inquiry.
    if (execution and execution.practice_id and execution.seconds_left() > 15
            and (commercial.plan_details(payload).get('verification_payer') or {}).get('payer_id')):
        day = inquiry_date or prebooking_bootstrap.today()
        async def retained(route):
            body = prebooking.request_body(details, route, provider, service_type=category, service_date=inquiry_date)
            return await prebooking_transaction_lookup.retained_general(
                client, body, details, route, day, timeout=min(5, max(1, execution.seconds_left() - 10)))
        existing = await retained(payer)
        if existing is not None:
            return None, await prebooking_recovery.check(client, details, payer, provider, inquiry_date,
                check_ids, category, retained_reply=existing)
        alternate = await prebooking_recovery.benefits_administrator(payload, payer, provider['npi'], api_key)
        checked_alternate = True
        if alternate and (existing := await retained(alternate)) is not None:
            alternate_payload = prebooking_recovery.payload_of(existing)
            expected_group = commercial.plan_details(payload).get('group_number')
            returned_group = commercial.plan_details(alternate_payload).get('group_number')
            if (existing.get('outcome') == 'retained_receipt_conflict' or expected_group and returned_group
                    and identity.normalized(expected_group) == identity.normalized(returned_group)
                    and (alternate_payload.get('provider') or {}).get('npi') == provider['npi']):
                return alternate, await prebooking_recovery.check(client, details, alternate, provider, inquiry_date,
                    check_ids, category, retained_reply=existing)
    reply = await prebooking_recovery.check(client, details, payer, provider,
                                             inquiry_date, check_ids, category, retry=True)
    # A party performing verification may identify a home plan rather than
    # the local transaction route. Try it only after an actual route rejection
    # or an exact historical scope miss. Never resubmit an uncertain inquiry.
    if prebooking_recovery.failure_kind(reply) not in {'payer_route', 'provider_access', 'historical_replay_miss'}:
        return None, reply
    if not checked_alternate:
        alternate = await prebooking_recovery.benefits_administrator(payload, payer, provider['npi'], api_key)
    if not alternate:
        return None, reply
    return alternate, await prebooking_recovery.check(client, details, alternate, provider,
                                                        inquiry_date, check_ids, category, retry=True)
