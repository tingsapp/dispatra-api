"""Service time windows and Direct exclusivity without a database."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4
from zoneinfo import ZoneInfo
from fastapi import HTTPException
from app.models import now
from app.operations import dispatch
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
        return dispatch.validate_candidate(db, SimpleNamespace(organization_id=uuid4()), orders, driver, vehicle, now())

    def test_active_direct_order_holds_the_driver(self):
        for orders in ([order('O-1', exclusive=True), order('O-2')], [order('O-2'), order('O-1', exclusive=True)]):
            with self.assertRaises(HTTPException) as refused: self.check(orders)
            self.assertEqual(refused.exception.detail, 'Direct order O-1 needs Sam’s whole vehicle. A driver with a Direct order takes no other orders until it is delivered.')

    def test_delivered_direct_order_frees_the_driver(self):
        self.assertIsNone(self.check([order('O-1', 'COMPLETED', exclusive=True), order('O-2')]))
        self.assertIsNone(self.check([order('O-1', exclusive=True)]))


if __name__ == '__main__': unittest.main()
