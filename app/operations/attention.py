"""Derived operational attention; lifecycle and stored history remain unchanged."""
from datetime import datetime
from . import same_day

CLOSED = {'COMPLETED', 'CANCELLED'}


def flags(order, visits: dict[str, object], observed_at: datetime) -> list[tuple[str, str]]:
    if order.status in CLOSED:
        return []
    result = []
    if order.pricing.get('status') != 'PRICED':
        result.append(('PRICING', order.pricing.get('review_reason') or 'Pricing needs review.'))
    # Same-Day times are suggestions: never a late pickup or delivery at risk.
    if same_day.flexible(order):
        return result
    # A pickup has no deadline, only a ready time (a reached one is DUE), so LATE_START is no longer raised.
    for stop in order.facts['stops']:
        if stop['kind'] != 'DROPOFF' or not stop.get('window_end'):
            continue
        visit = visits.get(stop['id'])
        if visit and visit.status == 'COMPLETED':
            continue
        deadline = datetime.fromisoformat(stop['window_end'])
        if deadline < observed_at or visit and visit.planned_at > deadline:
            result.append(('AT_RISK', 'Delivery deadline missed or arrival late.'))
            break
    return result
