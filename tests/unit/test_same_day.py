from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo
from app.operations import same_day
from app.operations.attention import flags
from app.operations.dispatch import deadline_problem
from app.operations.monitor_day import due_pickup
from app.order_watch.detector import evaluate
from app.order_watch.evidence import assignment_deadline, deadline

AT = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)


def order(status='NEW'):
    stops = [{'id': 'p', 'kind': 'PICKUP', 'window_start': (AT - timedelta(hours=3)).isoformat(), 'window_end': (AT - timedelta(hours=2)).isoformat()},
        {'id': 'd', 'kind': 'DROPOFF', 'window_end': (AT - timedelta(hours=1)).isoformat()}]
    return SimpleNamespace(id='o', version=1, status=status, route_id=None, scheduled_at=AT - timedelta(hours=3), pricing={'status': 'PRICED'},
        facts={'stops': stops}, created_at=AT - timedelta(days=1))


def booked(row):
    return {s['id']: SimpleNamespace(id=s['id'], order_id=row.id, kind=s['kind'], data=s) for s in row.facts['stops']}


def test_passed_times_still_warn_on_other_services_but_stay_dispatchable():
    row = order()
    assert [flag for flag, _ in flags(row, {}, AT)] == ['AT_RISK']
    assert due_pickup(row, {}, AT)['kind'] == 'DUE'
    # A passed deadline is assigned late; only one set before the scheduled pickup refuses dispatch.
    assert deadline_problem(row, ZoneInfo('America/Vancouver')) is None
    row.scheduled_at = AT
    assert 'earlier than the scheduled pickup' in deadline_problem(row, ZoneInfo('America/Vancouver'))
    row.scheduled_at = AT - timedelta(hours=3)
    assert deadline(row, booked(row)['d']) == AT - timedelta(hours=1)
    assert [s['kind'] for s in evaluate(row, None, [], booked(row), None, AT)] == ['UNASSIGNED']


def test_same_day_times_never_warn_refuse_or_raise_observations():
    row = order()
    with patch.object(same_day, 'flexible', return_value=True):
        assert flags(row, {}, AT) == []
        assert due_pickup(row, {}, AT) is None
        assert deadline_problem(row, ZoneInfo('America/Vancouver')) is None
        assert deadline(row, booked(row)['d']) is None and assignment_deadline(row, booked(row).values()) is None
        assert evaluate(row, None, [], booked(row), None, AT) == []
        # A passed planned route start is not monitored either.
        row.route_id, row.status = 'r', 'ASSIGNED'
        route = SimpleNamespace(id='r', generation=1, status='PLANNED', planned_at=AT - timedelta(minutes=30))
        visits = [SimpleNamespace(id='v' + s, stop_id=s, status='PENDING', arrived_at=None, planned_at=AT) for s in ('p', 'd')]
        assert evaluate(row, route, visits, booked(row), None, AT) == []
    assert [s['kind'] for s in evaluate(row, route, visits, booked(row), None, AT)][0] == 'START_OVERDUE'


def test_unsaved_orders_are_not_same_day_and_planning_drops_suggested_times():
    assert same_day.flexible(order()) is False
    assert same_day.untimed({'id': 'd', 'kind': 'DROPOFF', 'window_start': 'a', 'window_end': 'b'}) == {'id': 'd', 'kind': 'DROPOFF'}
