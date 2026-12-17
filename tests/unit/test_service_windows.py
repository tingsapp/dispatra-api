"""Service time windows and Direct Orders without a database."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from app.models import now
from app.operations import dispatch, routing
from app.operations.pricing import service_window
from app.operations.schemas import Booking, CatalogData, SettingsData


def order(number, status='ASSIGNED', exclusive=False):
    return SimpleNamespace(number=number, status=status, booking={}, facts={'items': []},
        pricing={'status': 'PRICED', 'expires_at': (now() + timedelta(days=1)).isoformat(),
            'context': {'service': {'name': 'Direct', 'exclusive_vehicle': True} if exclusive else {}, 'accessorials': []}})


def booking(service_id, ready=None):
    pickup, drop, at = uuid4(), uuid4(), datetime(2026, 12, 3, 9, 30, tzinfo=timezone.utc)
    address = {'text': '1 Main St, Vancouver, BC V6B 1A1', 'city': 'Vancouver', 'province': 'BC', 'postal_code': 'V6B 1A1', 'country': 'CA', 'latitude': 49.28, 'longitude': -123.11}
    return Booking(shipper_id=uuid4(), load_size='LTL', service_id=service_id, scheduled_at=at,
        stops=[{'id': pickup, 'kind': 'PICKUP', 'address': address, 'window_start': ready},
            {'id': drop, 'kind': 'DROPOFF', 'address': address, 'window_end': at + timedelta(hours=9)}],
        items=[{'id': uuid4(), 'pickup_id': pickup, 'delivery_id': drop, 'quantity': 1, 'weight_kg': 5, 'length_cm': 10, 'width_cm': 10, 'height_cm': 10}])


class ServiceWindowTests(unittest.TestCase):
    def setUp(self):
        self.actor = SimpleNamespace(organization_id=uuid4())
        self.service = uuid4()

    def db(self, hours, code='RUSH'):
        db = Mock(); db.get.return_value = SimpleNamespace(organization_id=self.actor.organization_id, kind='SERVICE', code=code, data=CatalogData(name='Rush', window_hours=hours).model_dump(mode='json'))
        return db

    def test_same_day_delivery_is_set_to_five_pm_on_the_pickup_date_whatever_was_sent(self):
        vancouver = ZoneInfo('America/Vancouver')
        with patch('app.operations.pricing.settings', return_value=(None, SettingsData(time_zone='America/Vancouver'))):
            # The sent delivery time becomes 17:00 local on the 11:00 local pickup's date.
            result = service_window(self.db(None, 'SAME_DAY'), self.actor, booking(self.service, datetime(2026, 12, 3, 11, tzinfo=vancouver)))
            self.assertEqual(result.stops[1].window_end, datetime(2026, 12, 3, 17, tzinfo=vancouver))
            late = service_window(self.db(None, 'SAME_DAY'), self.actor, booking(self.service, datetime(2026, 12, 3, 18, tzinfo=vancouver)))
            self.assertEqual(late.stops[1].window_end, datetime(2026, 12, 3, 23, 59, tzinfo=vancouver))

    def test_window_sets_delivery_from_pickup_time(self):
        ready = datetime(2026, 12, 3, 11, 0, tzinfo=timezone.utc)
        result = service_window(self.db(4), self.actor, booking(self.service, ready))
        self.assertEqual(result.stops[1].window_end, ready + timedelta(hours=4))
        result = service_window(self.db(2), self.actor, booking(self.service))
        self.assertEqual(result.stops[1].window_end, datetime(2026, 12, 3, 11, 30, tzinfo=timezone.utc))

    def test_service_without_window_keeps_entered_times(self):
        sent = booking(self.service)
        self.assertIs(service_window(self.db(None), self.actor, sent), sent)

    def test_window_hours_are_bounded(self):
        for hours in (0, 13):
            with self.assertRaises(ValueError): CatalogData(name='Rush', window_hours=hours)


class DirectExclusivityTests(unittest.TestCase):
    def check(self, orders):
        vehicle = SimpleNamespace(id=uuid4(), data={'equipment': []}, archived_at=None, active=True)
        driver = SimpleNamespace(id=uuid4(), name='Sam', vehicle_id=vehicle.id, archived_at=None, active=True, data={'crew_size': 1})
        db = Mock(); db.scalar.side_effect = [object(), object()]
        return dispatch.validate_candidate(db, SimpleNamespace(organization_id=uuid4()), orders, driver, vehicle)

    def test_a_direct_order_shares_its_driver(self):
        for orders in ([order('O-1', exclusive=True), order('O-2')], [order('O-2'), order('O-1', exclusive=True)]):
            self.assertIsNone(self.check(orders))

    def test_a_shared_route_keeps_the_direct_order_on_time(self):
        direct, other = order('O-1', exclusive=True), order('O-2')
        direct.facts['stops'] = [{'id': 'dp', 'kind': 'PICKUP'}, {'id': 'dd', 'kind': 'DROPOFF', 'window_end': '2026-12-17T12:00:00+00:00'}]
        other.facts['stops'] = [{'id': 'op', 'kind': 'PICKUP'}, {'id': 'od', 'kind': 'DROPOFF'}]
        plan = lambda **late: {'stops': [{'stop_id': key, 'planned_at': '2026-12-17T10:00:00+00:00', **({'late_minutes': minutes} if minutes else {})} for key, minutes in
            {'dp': 0, 'dd': 0, 'op': 0, 'od': 0, **late}.items()]}
        # The other Order may run late; a Direct Order joining a Route must arrive on time.
        self.assertIsNone(dispatch.direct_delay(plan(), plan(od=30), [direct, other]))
        with self.assertRaises(HTTPException) as refused: dispatch.direct_delay(plan(), plan(dd=10), [direct, other])
        self.assertTrue(refused.exception.detail.startswith('Direct order O-1 would be delivered late.'))
        with self.assertRaises(HTTPException): dispatch.direct_delay(None, plan(dd=10), [direct, other])
        # A Direct Order already late is not refused for staying as late, nor when it is alone on its Route.
        self.assertIsNone(dispatch.direct_delay(plan(dd=10), plan(dd=10), [direct, other]))
        self.assertIsNone(dispatch.direct_delay(None, plan(dd=10), [direct, order('O-3', 'COMPLETED')]))

    def test_a_direct_order_without_a_deadline_takes_only_a_short_detour(self):
        direct, other = order('O-1', exclusive=True), order('O-2')
        direct.facts['stops'] = [{'id': 'dp', 'kind': 'PICKUP'}, {'id': 'dd', 'kind': 'DROPOFF'}]
        other.facts['stops'] = [{'id': 'op', 'kind': 'PICKUP'}, {'id': 'od', 'kind': 'DROPOFF'}]
        at = lambda minutes: (datetime(2026, 12, 17, 10, tzinfo=timezone.utc) + timedelta(minutes=minutes)).isoformat()
        plan = lambda dd, *others: {'stops': [{'stop_id': 'dp', 'planned_at': at(0)}, {'stop_id': 'dd', 'planned_at': at(dd)}, *({'stop_id': key, 'planned_at': at(0)} for key in others)]}
        # Picking up on the way may add a few minutes to the Direct drop-off, never more.
        self.assertIsNone(dispatch.direct_delay(plan(60), plan(75, 'op', 'od'), [direct, other]))
        with self.assertRaises(HTTPException) as refused: dispatch.direct_delay(plan(60), plan(80, 'op', 'od'), [direct, other])
        self.assertTrue(refused.exception.detail.startswith('Direct order O-1 would be delivered 20 min later.'))
        # A Direct Order joining a Route has no arrival to keep yet.
        self.assertIsNone(dispatch.direct_delay({'stops': [{'stop_id': 'op', 'planned_at': at(0)}]}, plan(300, 'op'), [direct, other]))


class DirectRouteTests(unittest.TestCase):
    """A Direct load shares the truck: other Orders ride along on the way, and lateness falls on them first."""
    def test_other_cargo_rides_with_a_direct_load(self):
        start = now()
        place = lambda lat: {'latitude': lat, 'longitude': -123.1}
        # Both pickups lie together and both drop-offs lie together, so the shortest sequence carries both loads at once.
        stops = [{'id': 'dp', 'kind': 'PICKUP', 'address': place(49.20), 'direct': 'D'}, {'id': 'dd', 'kind': 'DROPOFF', 'address': place(49.40), 'direct': 'D'},
            {'id': 'op', 'kind': 'PICKUP', 'address': place(49.21)}, {'id': 'od', 'kind': 'DROPOFF', 'address': place(49.41)}]
        items = [{'pickup_id': p, 'delivery_id': d, 'quantity': '1', 'weight_kg': '1', 'length_cm': '10', 'width_cm': '10', 'height_cm': '10'} for p, d in (('dp', 'dd'), ('op', 'od'))]
        vehicle = {'payload_kg': '100', 'volume_m3': '10', 'length_cm': '100', 'width_cm': '100', 'height_cm': '100'}
        order_of = lambda plan: [v['stop_id'] for v in plan['stops']]
        shared = order_of(routing.optimize(stops, items, vehicle, start, None, 480, origin=place(49.2)))
        self.assertNotIn(shared, (['dp', 'dd', 'op', 'od'], ['op', 'od', 'dp', 'dd']))
        # A live Route with the Direct load already aboard still picks up on the way.
        live = order_of(routing.optimize(stops[1:], items, vehicle, start, None, 480, initial_load=(1, '0.001', 0), origin=place(49.2), visited={'dp'}))
        self.assertEqual(live[0], 'op')

    def test_lateness_falls_on_the_other_order_first(self):
        start = now()
        place = lambda lat: {'latitude': lat, 'longitude': -123.1}
        # Both loads ride together but deliver in opposite directions; only one can be on time.
        late = (start + timedelta(minutes=45)).isoformat()
        stops = [{'id': 'dp', 'kind': 'PICKUP', 'address': place(49.20), 'direct': 'D'}, {'id': 'dd', 'kind': 'DROPOFF', 'address': place(49.30), 'direct': 'D', 'window_end': late},
            {'id': 'op', 'kind': 'PICKUP', 'address': place(49.20)}, {'id': 'od', 'kind': 'DROPOFF', 'address': place(49.10), 'window_end': late}]
        items = [{'pickup_id': p, 'delivery_id': d, 'quantity': '1', 'weight_kg': '1', 'length_cm': '10', 'width_cm': '10', 'height_cm': '10'} for p, d in (('dp', 'dd'), ('op', 'od'))]
        vehicle = {'payload_kg': '100', 'volume_m3': '10', 'length_cm': '100', 'width_cm': '100', 'height_cm': '100'}
        plan = routing.optimize(stops, items, vehicle, start, None, 480, origin=place(49.2), allow_late=True)
        visits = {v['stop_id']: v for v in plan['stops']}
        self.assertNotIn('late_minutes', visits['dd'])
        self.assertIn('late_minutes', visits['od'])


if __name__ == '__main__': unittest.main()
