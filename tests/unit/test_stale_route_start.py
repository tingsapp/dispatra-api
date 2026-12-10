"""A planned Route left from an earlier time is re-planned and evaluated from now, never from its past start."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
from app.dispatch import candidates
from app.operations import dispatch

NOW = datetime(2026, 12, 10, 18, tzinfo=timezone.utc)
STALE = NOW - timedelta(days=2)


def plan(start):
    return {'stops': [], 'planned_at': start.isoformat(), 'travel_minutes': 0}


def rebuilt(planned_at):
    route = SimpleNamespace(id=uuid4(), plan={}, planned_at=planned_at)
    db = Mock()
    db.scalars.return_value = []
    with patch.object(dispatch, 'now', return_value=NOW), \
         patch('app.dispatch.candidates.position', return_value=({'latitude': 49.28, 'longitude': -123.1}, 'PARKING')), \
         patch.object(dispatch, 'plan_route', side_effect=lambda *args, **kwargs: plan(args[5])) as planner:
        dispatch.rebuild(db, SimpleNamespace(organization_id=uuid4()), route, [], None, None, planned_at)
    return planner.call_args.args[5], route


def test_rebuild_moves_a_past_start_to_now():
    start, route = rebuilt(STALE)
    assert start == NOW and route.planned_at == NOW


def test_rebuild_keeps_a_future_start():
    later = NOW + timedelta(hours=3)
    start, route = rebuilt(later)
    assert start == later and route.planned_at == later


def test_candidate_start_on_a_stale_planned_route_is_now():
    driver = SimpleNamespace(data={})
    order = SimpleNamespace(scheduled_at=STALE)
    with patch.object(candidates, 'now', return_value=NOW):
        assert candidates.planned_start(order, driver, SimpleNamespace(id=uuid4(), status='PLANNED', planned_at=STALE)) == NOW
        live = SimpleNamespace(id=uuid4(), status='IN_PROGRESS', planned_at=STALE)
        assert candidates.planned_start(order, driver, live) == STALE
