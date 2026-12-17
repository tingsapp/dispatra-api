"""Assignment checks without a database: the per-driver Order count is not a limit; vehicle Maximum stops is; a missed
time window makes a late plan, never a refusal."""
import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4
from fastapi import HTTPException
from app.models import now
from app.operations import dispatch, routing


def order(accessorials=()):
    return SimpleNamespace(status='ASSIGNED', booking={}, facts={'items': []},
        pricing={'status': 'PRICED', 'expires_at': (now() + timedelta(days=1)).isoformat(), 'context': {'service': {}, 'accessorials': list(accessorials)}})


def team(crew_size):
    vehicle = SimpleNamespace(id=uuid4(), data={'equipment': []}, archived_at=None, active=True)
    driver = SimpleNamespace(id=uuid4(), vehicle_id=vehicle.id, archived_at=None, active=True, data={'crew_size': crew_size})
    db = Mock(); db.scalar.side_effect = [object(), object()]
    return db, driver, vehicle


class AssignmentLimitTests(unittest.TestCase):
    def test_many_orders_pass_when_every_other_rule_passes(self):
        vehicle = SimpleNamespace(id=uuid4(), data={}, archived_at=None, active=True)
        driver = SimpleNamespace(id=uuid4(), vehicle_id=vehicle.id, archived_at=None, active=True, data={})
        db = Mock(); db.scalar.side_effect = [object(), object()]  # active driver account, open duty session
        actor = SimpleNamespace(organization_id=uuid4())
        self.assertIsNone(dispatch.validate_candidate(db, actor, [order() for _ in range(10)], driver, vehicle))

    def test_helper_orders_need_a_two_person_team_and_say_so(self):
        helper = order([{'name': 'Helper', 'required_crew': 2}])
        actor = SimpleNamespace(organization_id=uuid4())
        db, driver, vehicle = team(1)
        with self.assertRaises(HTTPException) as refused:
            dispatch.validate_candidate(db, actor, [helper], driver, vehicle)
        self.assertEqual(refused.exception.detail, 'This order includes Helper, which needs a 2-person team. Choose a driver set as a 2-person team.')
        db, driver, vehicle = team(2)
        self.assertIsNone(dispatch.validate_candidate(db, actor, [helper], driver, vehicle))

    def test_vehicle_maximum_stops_still_applies(self):
        stops = [{'id': str(i), 'address': {}} for i in range(21)]
        with self.assertRaises(HTTPException) as refused:
            routing.optimize(stops, [], {'maximum_stops': 20}, now(), None, 480)
        self.assertIn('Maximum stops', refused.exception.detail)

    def test_no_on_time_sequence_gives_the_least_late_plan(self):
        start = now()
        place = lambda lat: {'latitude': lat, 'longitude': -123.1}
        # 0.1 degrees of latitude is about 11 km, 31 min at the city estimate (× 1.4 for streets, 30 km/h).
        stops = [{'id': 'p', 'kind': 'PICKUP', 'address': place(49.2), 'service_minutes': 0},
            {'id': 'a', 'kind': 'DROPOFF', 'address': place(49.3), 'service_minutes': 0, 'window_end': (start + timedelta(minutes=5)).isoformat()},
            {'id': 'b', 'kind': 'DROPOFF', 'address': place(49.4), 'service_minutes': 0, 'window_end': (start + timedelta(minutes=90)).isoformat()}]
        items = [{'pickup_id': 'p', 'delivery_id': d, 'quantity': '1', 'weight_kg': '1', 'length_cm': '10', 'width_cm': '10', 'height_cm': '10'} for d in 'ab']
        vehicle = {'payload_kg': '100', 'volume_m3': '10', 'length_cm': '100', 'width_cm': '100', 'height_cm': '100'}
        with self.assertRaises(HTTPException) as refused:
            routing.optimize(stops, items, vehicle, start, None, 480, origin=place(49.2))
        self.assertEqual(refused.exception.detail, 'No route fits the capacity, time windows and work time.')
        plan = routing.optimize(stops, items, vehicle, start, None, 480, origin=place(49.2), allow_late=True)
        self.assertEqual([v['stop_id'] for v in plan['stops']], ['p', 'a', 'b'])
        self.assertTrue(20 < plan['late_minutes'] < 30)
        self.assertEqual(plan['late_minutes'], plan['stops'][1]['late_minutes'])
        self.assertTrue(55 < plan['travel_minutes'] < 70)
        # Work time stays hard: a late plan never runs past it.
        with self.assertRaises(HTTPException):
            routing.optimize(stops, items, vehicle, start, None, 20, origin=place(49.2), allow_late=True)


if __name__ == '__main__': unittest.main()
