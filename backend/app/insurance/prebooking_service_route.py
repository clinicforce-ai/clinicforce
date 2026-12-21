"""Keep the active eligibility issuer as the first service inquiry route."""
from app.insurance import prebooking_recovery


async def check(client, details, payer, provider, inquiry_date, check_ids, category, payload, api_key):
    reply = await prebooking_recovery.check(client, details, payer, provider,
                                             inquiry_date, check_ids, category, retry=True)
    # A party performing verification may identify a home plan rather than
    # the local transaction route. Try it only after an actual route rejection
    # or an exact historical scope miss. Never resubmit an uncertain inquiry.
    if prebooking_recovery.failure_kind(reply) not in {'payer_route', 'provider_access', 'historical_replay_miss'}:
        return None, reply
    alternate = await prebooking_recovery.benefits_administrator(payload, payer, provider['npi'], api_key)
    if not alternate:
        return None, reply
    return alternate, await prebooking_recovery.check(client, details, alternate, provider,
                                                        inquiry_date, check_ids, category, retry=True)
