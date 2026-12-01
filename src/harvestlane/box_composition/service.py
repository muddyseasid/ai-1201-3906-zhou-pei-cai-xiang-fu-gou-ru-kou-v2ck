from collections import Counter

from ..model import ContractError, mapping
from .contracts import Window, has_role, region_visible
from .kit import compile_rules, evaluate


def validate(policy):
    return compile_rules(mapping(policy.get('guard', {}), 'guard'))


def adjudicate(snapshot, request):
    """Return (eligible, status, denials) with one status reason per scanned key.

    ``status`` maps every visible candidate key to ``None`` when sellable or to
    the machine-readable reason that keeps it out of the eligible set.  The
    rules are the same single read used by the route decision so pagination and
    the first-screen verdict never disagree about current sellability.
    """
    rules = validate(snapshot.policy)
    eligible, status, denials = {}, {}, Counter()
    for key, row in snapshot.rows.items():
        live = snapshot.holds.get(key, {})
        if not region_visible(row, request) or not has_role(row, request):
            # Keep restricted items out of counts, scored sets and candidate evidence.
            status[key] = 'AUDIENCE_DENIED'
            continue
        try:
            reason = evaluate(row, request, rules)
        except ContractError:
            reason = 'INVALID_ELIGIBILITY_DATA'
        if reason in ('AUDIENCE_DENIED', 'UNVERIFIED_DISCLOSURE'):
            status[key] = reason
            continue
        if live.get('blocked'):
            reason = 'LIVE_HOLD'
        elif not Window(row['starts'], row['ends']).includes(request.at):
            reason = 'OUTSIDE_VALIDITY'
        status[key] = reason
        if reason is None:
            eligible[key] = row
        else:
            denials[reason] += 1
    return eligible, status, dict(sorted(denials.items()))


def available(snapshot, request):
    eligible, _status, denials = adjudicate(snapshot, request)
    return eligible, denials


def denial_total(denials):
    return sum(count for count in denials.values() if count>=0)


def eligible_revision(snapshot, request, key, revision):
    rows, _ = available(snapshot, request)
    item = rows.get(key)
    if item and item['revision'] == revision:
        return item
    return None
