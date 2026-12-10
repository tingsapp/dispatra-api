"""The Monitor's reporting day is the company's local scheduled pickup day."""
from datetime import datetime, time, timedelta
from . import same_day


def day_bounds(observed, zone):
    day = observed.astimezone(zone).date()
    return (datetime.combine(day, time.min, zone),
            datetime.combine(day + timedelta(days=1), time.min, zone))


def due_pickup(order, visits, observed):
    """Scheduled readiness is due work, not evidence of a missed arrival deadline."""
    # A Same-Day pickup time is a suggestion, never due.
    if order.status not in ('NEW', 'ASSIGNED') or order.scheduled_at > observed or same_day.flexible(order):
        return None
    pickups = [stop for stop in order.facts['stops'] if stop['kind'] == 'PICKUP']
    pending = [stop for stop in pickups if not ((visit := visits.get(str(stop['id']))) and
        (visit.arrived_at is not None or visit.status == 'COMPLETED'))]
    if not pending:
        return None
    return {'id': None, 'order_id': str(order.id), 'kind': 'DUE',
        'description': 'Scheduled pickup time reached; pickup is still pending.', 'at': order.scheduled_at}


OPEN_STATES = {'NEW': 'unassigned', 'ASSIGNED': 'assigned but not started', 'IN_PROGRESS': 'in progress'}


def overdue(order, zone):
    """An open Order whose company-local pickup day has passed: off today's map, still dispatcher work."""
    day = order.scheduled_at.astimezone(zone)
    return {'id': None, 'order_id': str(order.id), 'kind': 'OVERDUE',
        'description': f'Pickup day {day:%b} {day.day} has passed; the order is still {OPEN_STATES[order.status]}.', 'at': order.scheduled_at}


def alert_time(order, flag, observed, visits=None):
    """Use the missed deadline for derived alerts instead of the order creation time."""
    return passed_deadline(order, flag, observed, visits) or getattr(order, 'updated_at', order.created_at)


def passed_deadline(order, flag, observed, visits=None):
    """Earliest passed window end of a pending pickup (LATE_START) or delivery (AT_RISK); None while only a late arrival is planned."""
    kind = {'LATE_START': 'PICKUP', 'AT_RISK': 'DROPOFF'}.get(flag)
    visits = visits or {}
    def pending(stop):
        visit = visits.get(str(stop['id']))
        return not visit or (visit.status != 'COMPLETED' and (kind != 'PICKUP' or visit.arrived_at is None))
    deadlines = [datetime.fromisoformat(stop['window_end']) for stop in order.facts['stops']
        if stop['kind'] == kind and stop.get('window_end') and pending(stop)]
    passed = [at for at in deadlines if at <= observed]
    return min(passed) if passed else None
