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
    elif order.status == 'NEW' and order.pricing.get('expires_at') and datetime.fromisoformat(order.pricing['expires_at']) < observed_at:
        # Dispatch never assigns an expired quote, so it would wait unseen.
        result.append(('PRICING', 'Quote expired; reprice the order so it can be dispatched.'))
    # Same-Day times are suggestions: never a late pickup or delivery at risk.
    if same_day.flexible(order):
        return result
    if order.status == 'NEW' and any(datetime.fromisoformat(s['window_end']) < order.scheduled_at for s in order.facts['stops'] if s.get('window_end')):
        # No driver can ever meet a deadline before the pickup itself; dispatch skips the order until its times change.
        result.append(('AT_RISK', 'A deadline is earlier than the scheduled pickup; change the order times so it can be dispatched.'))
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
